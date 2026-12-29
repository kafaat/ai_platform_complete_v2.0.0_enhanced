"""Run ONE service in an isolated process on a disposable local PG cluster, never production."""

from __future__ import annotations

import asyncio
import csv
import importlib
import json
import os
import secrets
import sys
from pathlib import Path
from urllib.parse import urlencode
from uuid import uuid4

import asyncpg
import httpx

ROOT = Path(__file__).resolve().parents[3]


def dsn(login):
    return f"postgresql://{login}@/{os.environ['PGDATABASE']}?" + urlencode(
        {"host": os.environ["PGHOST"], "port": os.environ["PGPORT"]}
    )


class Lab:
    def __init__(self, service):
        self.service = service
        self.results = {}
        self.rows = {}
        with (ROOT / "route_inventory.csv").open(encoding="utf-8-sig") as f:
            for row in csv.DictReader(f):
                if row["service"] == service:
                    row["line"] = int(row["line"])
                    name = row.pop("function")
                    if name in self.rows:
                        name = row["path"]
                    self.rows[name] = row

    async def request(self, name, *, path=None, note="", expected=200, kind=None, **kwargs):
        row = self.rows[name]
        url = row["path"].format(**(path or {}))
        response = await self.client.request(row["method"], url, **kwargs)
        status = response.status_code
        if status != expected:
            raise AssertionError(f"{row['method']} {url} returned {status}, expected {expected}")
        assert name not in self.results
        self.results[name] = {
            **row,
            "status": status,
            "kind": kind or "success",
            "note": "ASGI " + note,
        }
        print(name, status, flush=True)
        return response

    async def run(self, fn):
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=importlib.import_module("main").app),
            base_url="http://local.test",
        ) as self.client:
            await fn(self)
        assert self.results.keys() == self.rows.keys(), self.rows.keys() - self.results.keys()
        return list(self.results.values())


async def actuator(lab):
    import actuator_runtime as rt
    import jwt

    assert rt.ACTUATOR_MODE == "disabled"
    assert not rt._manual_commands_enabled(rt.FEATURE_MANUAL_ACTUATOR_COMMANDS)
    assert (await lab.client.get("/v1/commands")).status_code == 401
    tenant = uuid4()
    cid = str(uuid4())

    def auth(tid):
        import time

        now = int(time.time())
        claims = {
            "iss": "sahool-auth",
            "sub": "12",
            "tenant_id": str(tid),
            "role": "manager",
            "aud": "sahool",
            "iat": now,
            "exp": now + 120,
            "jti": str(uuid4()),
            "type": "access",
        }
        return {
            "Authorization": "Bearer "
            + jwt.encode(claims, os.environ["JWT_SECRET"], algorithm="HS256")
        }

    headers = auth(tenant)
    assert (await lab.client.get("/readyz")).status_code == 503
    assert (await lab.client.get("/v1/commands", headers=headers)).status_code == 503
    async with asyncpg.create_pool(os.environ["DATABASE_URL"], min_size=1, max_size=3) as rt._pool:
        await lab.admin.execute(
            """INSERT INTO device_commands_log
          (tenant_id,device_id,command,status,command_id,delivery_state,queued_at,ack_deadline)
          VALUES ($1,'fixture','close','queued',$2,'queued',now()-interval '2 minutes',now()-interval '1 minute')""",
            tenant,
            cid,
        )
        for name in ("health", "/health", "readyz", "idempotency_metrics", "prometheus_metrics"):
            await lab.request(name, note="actuator disabled, test PG pool, no MQTT")
        denied = await lab.request(
            "send_command",
            json={"device_id": "fixture", "command": "close"},
            headers=headers,
            note="valid local JWT, manual safety gate, no MQTT",
            kind="denied",
            expected=403,
        )
        assert (
            denied.json()["detail"]["error"] == "manual_actuator_commands_disabled_by_safety_policy"
        )
        for name in ("list_commands", "get_command", "list_unconfirmed_closes"):
            item = await lab.request(
                name,
                headers=headers,
                path={"command_id": cid},
                note="local JWT, PG limited role, simulated history, no MQTT",
            )
            if name == "list_commands":
                assert [x["command_id"] for x in item.json()["commands"]] == [cid]
            if name == "get_command":
                assert item.json()["command_id"] == cid
                assert item.json()["delivery_state"] == "expired"
                assert item.json()["delivery_reason"] == "publication_unconfirmed"
        assert (
            await lab.client.get("/v1/commands/" + cid, headers=auth(uuid4()))
        ).status_code == 404


async def restricted_dsn(login):
    url = dsn(login)
    conn = await asyncpg.connect(url)
    try:
        safe = await conn.fetchval(
            """SELECT current_user = $1 AND session_user = current_user
               AND current_database() = 'v8field' AND inet_server_addr() IS NULL
               AND NOT (rolsuper OR rolbypassrls OR rolcreaterole OR rolcreatedb OR rolreplication)
               FROM pg_catalog.pg_roles WHERE rolname = current_user""",
            login,
        )
        if not safe:
            raise RuntimeError("Unsafe service connection")
        return url
    finally:
        await conn.close()


async def run(service):
    if (
        service not in {"actuator-service", "weather-service", "scout-ingest-service"}
        or not __debug__
        or os.getenv("SAHOOL_DISPOSABLE_FIELD_LAB") != "1"
        or not os.getenv("PGHOST", "").startswith("/tmp/")
        or "," in os.environ["PGHOST"]
        or os.environ["PGDATABASE"] != "v8field"
    ):
        raise SystemExit("Requires explicit opt-in, disposable v8field and private local socket")
    key = secrets.token_hex(32)
    os.environ.update(
        ACTUATOR_MODE="disabled",
        FEATURE_MANUAL_ACTUATOR_COMMANDS="0",
        MQTT_BROKER_URL="",
        JWT_SECRET=key,
        JWT_PUBLIC_KEY="",
        SAHOOL_OWNER_CALLS="required",
        OPEN_METEO_API_KEY="",
        OPEN_METEO_COMMERCIAL_MODE="0",
    )
    sys.path[:0] = [
        str(ROOT / "services" / service),
        str(ROOT / "services" / service / "tests"),
        str(ROOT),
    ]
    lab = Lab(service)
    if service == "weather-service":
        from field_weather import weather

        return await lab.run(weather)
    lab.admin = await asyncpg.connect()
    try:
        assert await lab.admin.fetchval(
            "SELECT current_database() = 'v8field' AND inet_server_addr() IS NULL"
        )
        if service == "actuator-service":
            os.environ["DATABASE_URL"] = await restricted_dsn("sahool_actuator_api")
            return await lab.run(actuator)
        if service == "scout-ingest-service":
            from field_scout import scout, setup

            os.environ.update(
                DATABASE_URL=await restricted_dsn("sahool_ingest"),
                SCOUT_GRANT_ADMIN_DATABASE_URL=await restricted_dsn("sahool_scout_grant_admin"),
            )
            setup(key)
            return await lab.run(scout)
        raise ValueError(service)
    finally:
        await lab.admin.close()


if __name__ == "__main__":
    result = asyncio.run(run(sys.argv[1]))
    Path(sys.argv[2]).write_text(
        json.dumps(result, ensure_ascii=False, indent=2) + "\n", encoding="utf-8"
    )
