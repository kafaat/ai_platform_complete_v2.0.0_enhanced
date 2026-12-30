"""Isolated F05 topology. Management enrollment uses a trusted HTTP client only."""

import asyncio
import os
import runpy
import socket
import ssl
import subprocess
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import httpx
import pytest

pytestmark = pytest.mark.skipif(
    os.getenv("RUN_ISOLATED_LEASE_INGRESS") != "1",
    reason="requires isolated Docker host, nginx, OpenSSL and loopback",
)
ROOT = Path(__file__).resolve().parents[3]
LEASE = "/api/v1/realtime/xiaozhi/leases"


@asynccontextmanager
async def serve(app):
    import uvicorn

    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        server = uvicorn.Server(
            uvicorn.Config(
                app,
                access_log=False,
                log_level="error",
                lifespan="off",
                proxy_headers=True,
                forwarded_allow_ips="127.0.0.1",
            )
        )
        task = asyncio.create_task(server.serve(sockets=[sock]))
        try:
            async with asyncio.timeout(10):
                while not server.started:
                    await asyncio.sleep(0.02)
            yield sock.getsockname()[1]
        finally:
            server.should_exit = True
            await task


def block(path):
    raw = (ROOT / path).read_text()
    start = raw.index("location ^~ /api/v1/realtime/ {")
    return raw[start : raw.index("}", start) + 1].replace(
        "include    /etc/nginx/proxy_params.conf;", (ROOT / "nginx/proxy_params.conf").read_text()
    )


@asynccontextmanager
async def gateways(standard, dedicated):
    with tempfile.TemporaryDirectory() as folder:
        d = Path(folder)
        subprocess.run(
            [
                "openssl",
                "req",
                "-x509",
                "-newkey",
                "rsa:2048",
                "-nodes",
                "-days",
                "1",
                "-subj",
                "/CN=localhost",
                "-addext",
                "subjectAltName=IP:127.0.0.1",
                "-keyout",
                str(d / "test.key"),
                "-out",
                str(d / "test.crt"),
            ],
            check=True,
            capture_output=True,
        )
        sockets = [socket.socket() for _ in range(3)]
        for sock in sockets:
            sock.bind(("127.0.0.1", 0))
        ports = [sock.getsockname()[1] for sock in sockets]
        for sock in sockets:
            sock.close()
        blocks = [
            block("frontend/nginx.conf"),
            block("nginx/nginx.v9.conf"),
            (ROOT / "nginx/xiaozhi-leases.inc").read_text(),
        ]
        servers = "".join(
            f"server {{ listen 127.0.0.1:{port} ssl; {locations} location / {{ return 404; }} }}"
            for port, locations in zip(ports, blocks, strict=True)
        )
        (d / "nginx.conf").write_text(f"""events {{}}
        http {{
            access_log off;
            ssl_certificate /test/test.crt;
            ssl_certificate_key /test/test.key;
            limit_req_zone $binary_remote_addr zone=sahool_api:1m rate=30r/s;
            limit_req_zone $binary_remote_addr zone=api_limit:1m rate=30r/s;
            upstream frontend_realtime {{ server 127.0.0.1:{standard}; }}
            upstream realtime_backend {{ server 127.0.0.1:{standard}; }}
            upstream xiaozhi_backend {{ server 127.0.0.1:{dedicated}; }}
            {servers}
        }}""")
        name = "lease-ingress-" + uuid4().hex
        subprocess.run(
            [
                "docker",
                "run",
                "--rm",
                "-d",
                "--network",
                "host",
                "--name",
                name,
                "-v",
                f"{d}:/test:ro",
                "nginx:1.28-alpine",
                "nginx",
                "-c",
                "/test/nginx.conf",
                "-g",
                "daemon off;",
            ],
            check=True,
            stdout=subprocess.DEVNULL,
        )
        try:
            urls = [f"https://127.0.0.1:{port}" for port in ports]
            ctx = ssl.create_default_context(cafile=str(d / "test.crt"))
            async with httpx.AsyncClient(verify=ctx, trust_env=False) as client:
                async with asyncio.timeout(10):
                    while True:
                        try:
                            if (await client.get(urls[-1] + "/")).status_code == 404:
                                break
                        except httpx.ConnectError:
                            pass
                        await asyncio.sleep(0.1)
                yield client, urls
        finally:
            subprocess.run(["docker", "stop", "--time", "2", name], stdout=subprocess.DEVNULL)


def test_distinct_tls_entrypoints_expiry_account_change_and_repeated_close():
    from test_xiaozhi import (
        Authority,
        DeviceLeases,
        Providers,
        Recognizer,
        create_gateway,
        enrollment,
    )

    async def run():
        regular = runpy.run_path(str(ROOT / "services/realtime-session/main.py"))["app"]
        now = [1_800_000_000]
        store = DeviceLeases(Authority(), clock=lambda: now[0])
        app = create_gateway(leases=store, recognizer=Recognizer(), providers=Providers())
        first = {"Authorization": "Bearer user-token"}
        second = {"Authorization": "Bearer other-user"}
        try:
            async with (
                serve(regular) as session,
                serve(app) as device,
                gateways(session, device) as (client, urls),
            ):
                for origin in urls[:2]:
                    response = await client.post(origin + LEASE, headers=first, json=enrollment())
                    assert (
                        response.status_code == 404
                        and response.headers["cache-control"] == "no-store"
                    )
                url = urls[-1] + LEASE
                assert (
                    await client.post(url, headers={**first, "Origin": urls[0]}, json=enrollment())
                ).status_code == 403
                assert (await client.get(url)).status_code == 405
                assert (await client.get(urls[-1] + "/api/v1/realtime/sessions")).status_code == 404

                async def grant(headers, **changes):
                    response = await client.post(url, headers=headers, json=enrollment(**changes))
                    assert (
                        response.status_code == 201
                        and response.headers["cache-control"] == "no-store"
                    )
                    data = response.json()
                    assert data["expires_at"] == now[0] + 300 and data["voice_read_only"] is True
                    return url + "/" + data["session_id"]

                a = await grant(first)
                b = await grant(second, device_id="aa:bb:cc:dd:ee:02", client_id=str(uuid4()))
                assert (await client.delete(a, headers=second)).status_code == 404
                assert (await client.delete(a, headers=first)).json()["status"] == "CLOSED"
                assert (await client.delete(a, headers=first)).status_code == 404
                assert (await client.delete(b, headers=second)).status_code == 200
                expired = await grant(first)
                now[0] += 301
                renewed = await grant(first)
                assert expired != renewed
                assert (await client.delete(expired, headers=first)).status_code == 404
                assert (await client.delete(renewed, headers=first)).status_code == 200
        finally:
            store.close()

    asyncio.run(run())
