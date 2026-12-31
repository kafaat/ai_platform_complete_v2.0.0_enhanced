"""Opt-in phone-width Chromium → settings API → disposable PostgreSQL readback.

Build frontend/dist first. Uses the D01 local actor and RLS fixtures, not external identity.
"""

import asyncio
import json
import os
from pathlib import Path

import pytest

from tests_v9.test_water_source_assignment_journey_live_pg import _run

pytestmark = pytest.mark.integration
FRONTEND = Path(__file__).resolve().parents[1] / "frontend"


@pytest.mark.skipif(
    os.getenv("RUN_FARM_SETTINGS_BROWSER") != "1", reason="isolated browser and PG only"
)
@pytest.mark.parametrize("link", ["gis_catalog", "field_services"])
def test_farm_toggle_survives_a_fresh_page_and_records_two_versions(link):
    async def exercise(client, db, fields, _actor):
        from api import platform_runtime
        from api.routers import settings

        from shared.agronomy.agronomic_settings import enabled_links

        client._transport.app.include_router(settings.router)
        farm, tenant = await db.fetchrow(
            "SELECT farm_id,tenant_id FROM fields WHERE field_id=$1", fields[0]
        )
        api_key = "links." + link
        initial = await client.get("/api/v1/settings", params={"farm_id": farm})
        assert initial.status_code == 200, initial.text
        item = next(s for s in initial.json()["settings"] if s["key"] == api_key)
        assert item["version"] == 0
        assert (FRONTEND / "dist/index.html").is_file()
        worker = await asyncio.create_subprocess_exec(
            "node",
            "e2e/farm-settings-readback.mjs",
            cwd=FRONTEND,
            env={k: os.environ[k] for k in ("PATH", "HOME", "CHROMIUM_BINARY") if k in os.environ},
            stdin=asyncio.subprocess.PIPE,
            stdout=asyncio.subprocess.PIPE,
        )

        async def send(data):
            worker.stdin.write(json.dumps(data).encode() + b"\n")
            await worker.stdin.drain()

        try:
            await send({"id": farm, "label": item["label_ar"]})
            writes = []
            while line := await asyncio.wait_for(worker.stdout.readline(), 60):
                request = json.loads(line)
                method, path, body = request["method"], request["url"], request["data"]
                assert method in {"GET", "PUT"} and path.partition("?")[0] == "/api/v1/settings"
                if method == "PUT":
                    assert body["key"] == api_key and body["farm_id"] == farm
                    assert body["expected_version"] == len(writes)
                response = await client.request(method, path, json=body)
                assert response.is_success, response.text
                if method == "PUT":
                    key = settings.stored_key(farm, settings.AGRONOMIC_SETTINGS[api_key])
                    row = await db.fetchval(
                        "SELECT value::text FROM settings WHERE tenant_id=$1 AND scope='farm' AND key=$2",
                        tenant,
                        key,
                    )
                    stored = json.loads(row)
                    # Read through the field-side resolver under the restricted role.
                    async with platform_runtime._DB_POOL.acquire() as role, role.transaction():
                        await role.execute(
                            "SELECT set_config('app.current_tenant', $1, true)", str(tenant)
                        )
                        current = await enabled_links(role, str(tenant), fields[0])
                        other = await enabled_links(role, str(tenant), fields[1])
                        assert current[link] is (not writes)
                        assert other[link] is False
                    writes.append((stored["version"], stored["value"]["value"]))
                await send({"status": response.status_code, "body": response.json()})
            assert await asyncio.wait_for(worker.wait(), 15) == 0
            assert writes == [(1, 1), (2, 0)]
        finally:
            if worker.returncode is None:
                worker.kill()
                await worker.wait()
            await db.execute("DELETE FROM settings WHERE tenant_id=$1", tenant)

    _run(exercise)
