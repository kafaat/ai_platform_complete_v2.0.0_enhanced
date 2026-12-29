"""H01 gated browser slice. Use disposable databases only. No equipment adapter or external data."""

import asyncio
import json
import os
import shutil
import socket
import subprocess
import tempfile
from contextlib import asynccontextmanager
from pathlib import Path
from uuid import uuid4

import pytest
import test_wx10_10_dispatch_authorization as fixtures

ROOT = Path(__file__).resolve().parents[3]
pytestmark = pytest.mark.skipif(
    os.getenv("RUN_ISOLATED_DECISION_BROWSER") != "1",
    reason="requires loopback Docker/nginx, Chromium, frontend deps, PostGIS, decision DB and JetStream",
)


@asynccontextmanager
async def serve(app):
    import uvicorn

    sock = socket.socket()
    sock.bind(("127.0.0.1", 0))
    server = uvicorn.Server(uvicorn.Config(app, log_level="error", lifespan="off"))
    task = asyncio.create_task(server.serve(sockets=[sock]))
    try:
        async with asyncio.timeout(8):
            while not server.started:
                await asyncio.sleep(0.02)
        yield sock.getsockname()[1]
    finally:
        server.should_exit = True
        await task
        sock.close()


@asynccontextmanager
async def gateway(platform):
    import httpx

    raw = (ROOT / "nginx/nginx.v9.conf").read_text()
    block = raw.split("location /api/v1/ {", 1)[1].split("\n        }", 1)[0]
    block = block.replace("${PLATFORM_EDGE_TOKEN}", uuid4().hex)
    block = block.replace(
        "include    /etc/nginx/proxy_params.conf;", (ROOT / "nginx/proxy_params.conf").read_text()
    )
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        port = sock.getsockname()[1]
    config = f"""events {{}}
    http {{
      access_log off;
      limit_req_zone $binary_remote_addr zone=api_limit:1m rate=30r/s;
      upstream platform_backend {{ server 127.0.0.1:{platform}; }}
      server {{ listen 127.0.0.1:{port}; location /api/v1/ {{ {block} }} }}
    }}"""
    name = "isolated-history-" + uuid4().hex
    with tempfile.TemporaryDirectory(dir=ROOT) as folder:
        path = Path(folder) / "nginx.conf"
        path.write_text(config)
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
                f"{path}:/etc/nginx/nginx.conf:ro",
                "nginx:1.28-alpine",
            ],
            stdout=subprocess.DEVNULL,
            check=True,
        )
        try:
            url = f"http://127.0.0.1:{port}"
            async with httpx.AsyncClient(trust_env=False) as client, asyncio.timeout(10):
                while True:
                    try:
                        result = await client.get(url + "/api/v1/decisions/review-queue")
                        if result.status_code == 401:
                            break
                    except httpx.ConnectError:
                        pass
                    await asyncio.sleep(0.1)
            yield url
        finally:
            subprocess.run(["docker", "stop", "--time", "2", name], stdout=subprocess.DEVNULL)


async def journey(monkeypatch):
    import main as decisions
    import task_relay
    from api import platform_runtime
    from api.routers.decision_review import router
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI
    from persistence import claim_execution_request, record_execution_receipt

    import nats

    tenant = str(uuid4())
    monkeypatch.setattr(fixtures, "TENANT", tenant)
    key = uuid4().hex
    for name in ("DECISION_SERVICE_TOKEN", "DECISION_SERVICE_AUTH_TOKEN"):
        monkeypatch.setenv(name, key)
    monkeypatch.setenv("DECISION_SERVICE_SOR_ENABLED", "true")
    bff = FastAPI()
    bff.include_router(router)
    async with (
        serve(decisions.app) as port,
        serve(bff) as platform,
        fixtures._live_platform(monkeypatch) as (admin, field, actors, _grant),
        gateway(platform) as edge,
    ):
        monkeypatch.setenv("DECISION_SERVICE_URL", f"http://127.0.0.1:{port}")
        candidate, _ = await fixtures._issue(monkeypatch, admin, field, actors, "browser")
        _, (_, decision, _, _) = await fixtures._versioned_plan(
            field=field,
            reviewer=actors[0],
            issued=candidate,
            learning=True,
        )

        def identity(subject, tenant_id):
            user = UserSchema(
                user_id=subject, tenant_id=tenant_id, role=UserRole.MANAGER, name_ar="demo"
            )
            return dict(
                user={"id": subject, "role": "manager"},
                tenantId=tenant_id,
                token=platform_runtime.create_token(user),
            )

        denied = []
        for tid in (tenant, str(uuid4())):
            farm = uuid4().hex
            actor = await admin.fetchval(
                """INSERT INTO users(email,password_hash,full_name,role,tenant_id)
                   VALUES ($1,'disabled','secondary','manager',$2) RETURNING id""",
                uuid4().hex + "@example.invalid",
                tid,
            )
            await admin.execute(
                "INSERT INTO farms(farm_id,tenant_id,name) VALUES ($1,$2,'other')", farm, tid
            )
            await admin.execute(
                """INSERT INTO farm_access_grants(tenant_id,user_id,farm_id,granted_by)
                                   VALUES ($1,$2,$3,'test-owner')""",
                tid,
                str(actor),
                farm,
            )
            denied.append(identity(str(actor), tid))
        model = "model-" + uuid4().hex
        connection = await nats.connect(os.environ["TEST_NATS_URL"], allow_reconnect=False)
        js = connection.jetstream()
        topic, stream = task_relay.subject(tenant), "BROWSER_" + uuid4().hex
        await js.add_stream(name=stream, subjects=[topic])
        sub = await js.pull_subscribe(topic, durable="browser_task", stream=stream)
        runner = await asyncio.create_subprocess_exec(
            "node",
            "e2e/farm180-decision-readback.mjs",
            cwd=ROOT / "frontend",
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
            env={
                **os.environ,
                "CHROMIUM_BINARY": os.getenv("CHROMIUM_BINARY") or shutil.which("chromium"),
            },
        )

        async def exchange(**data):
            runner.stdin.write(json.dumps(data).encode() + b"\n")
            await runner.stdin.drain()
            answer = await asyncio.wait_for(runner.stdout.readline(), 75)
            assert answer, "isolated browser closed without readback"
            return json.loads(answer)

        try:
            seed = await exchange(
                actors=[identity(a, tenant) for a in actors[1:]],
                denied=denied,
                field=field,
                season=candidate["season_id"],
                gateway=edge,
                model=model,
            )
            rid = seed["rid"]
            assert await task_relay.publish_one(js, tenant, stream)
            (message,) = await sub.fetch(1, timeout=3)
            assert json.loads(message.data) == {"tenant_id": tenant, "execution_request_id": rid}
            delivery = dict(
                tenant_id=tenant,
                execution_request_id=rid,
                adapter_id="human-provider",
                delivery_token=uuid4().hex,
            )
            claim = await claim_execution_request(**delivery, adapter_kind="task")
            assert claim["plan_window_remaining_s"] > 0
            receipt = uuid4().hex
            assert (
                await record_execution_receipt(
                    **delivery,
                    receipt_id=receipt,
                    receipt_status="accepted",
                    receipt_payload={"provider_task_id": "browser-test-only"},
                )
            )["status"] == "ok"
            await message.ack_sync()
            screen = (await exchange(receipt=receipt, attempt=claim["delivery_attempt_id"]))["text"]
            assert await asyncio.wait_for(runner.wait(), 20) == 0
            db = await fixtures._connect()
            try:
                async with db.transaction():
                    await db.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
                    (row,) = await db.fetch(
                        """SELECT x.execution_request_id,x.receipt_id,o.outcome_id,l.learning_attribution_id,
                                  l.model_id,e.status
                           FROM decision_execution_requests x
                           JOIN outcome_record o USING (tenant_id,execution_request_id,decision_id)
                           JOIN decision_learning_attributions l USING (tenant_id,execution_request_id,
                                                                       decision_id,outcome_id)
                           JOIN decision_outbox_events e ON e.tenant_id=x.tenant_id
                              AND e.aggregate_id=x.execution_request_id AND e.event_type='EXECUTION_REQUEST_CREATED'
                           WHERE x.tenant_id=$1 AND x.decision_id=$2""",
                        tenant,
                        decision,
                    )
                    assert (
                        row["execution_request_id"],
                        row["receipt_id"],
                        row["model_id"],
                        row["status"],
                    ) == (rid, receipt, model, "published")
                    assert all(
                        str(row[k]) in screen
                        for k in (
                            "execution_request_id",
                            "receipt_id",
                            "outcome_id",
                            "learning_attribution_id",
                            "model_id",
                        )
                    )
            finally:
                await db.close()
        finally:
            if runner.returncode is None:
                runner.terminate()
                await runner.wait()
            await js.delete_stream(stream)
            await connection.close()


def test_browser_recovers_one_confirmed_task_after_lost_response(monkeypatch):
    asyncio.run(journey(monkeypatch))
