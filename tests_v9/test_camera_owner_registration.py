"""POST /cameras/register exercises v346 under the platform's real RLS role."""

from __future__ import annotations

import asyncio
import json
import os
import re
import secrets
from pathlib import Path
from uuid import uuid4

import httpx
import pytest


@pytest.fixture
def camera_app(monkeypatch):
    from fastapi import FastAPI

    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services/sahool-platform")
    )
    monkeypatch.delenv("DENYLIST_REDIS_URL", raising=False)
    monkeypatch.delenv("REDIS_URL", raising=False)
    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "0")
    from api import platform_runtime as runtime
    from api.routers import cameras
    from core.canonical_schemas import UserRole, UserSchema

    app = FastAPI()
    app.include_router(cameras.router)
    secret = secrets.token_hex(32)
    monkeypatch.setattr(runtime, "JWT_SECRET", secret)
    monkeypatch.setattr(runtime, "JWT_VERIFY_KEY", secret)
    monkeypatch.setattr(runtime, "JWT_VERIFY_ALGORITHM", "HS256")
    monkeypatch.setattr(runtime, "_DENYLIST", runtime.InMemoryDenylist())
    actor = UserSchema("registrar", str(uuid4()), UserRole.MANAGER, "operator")
    client = httpx.AsyncClient(
        base_url="https://camera.test",
        transport=httpx.ASGITransport(app=app),
        headers={"Authorization": "Bearer " + runtime.create_token(actor)},
    )
    return runtime, actor, client


REGISTER = "/api/v1/cameras/register"
CAMERA = {
    "camera_id": "عين-٧",
    "name_ar": "كاميرا الحقل",
    "camera_type": "timelapse",
    "capture_interval_min": 10,
    "field_id": "demo",
}


@pytest.mark.unit
def test_camera_preview_and_persistence_boundaries(camera_app, monkeypatch):
    runtime, user, client = camera_app
    monkeypatch.setattr(runtime, "_DB_POOL", None)

    async def scenario():
        async with client:
            preview = await client.post(REGISTER, json=CAMERA)
            assert preview.status_code == 200
            assert preview.json()["camera"]["camera_id"] == CAMERA["camera_id"]
            assert "persisted" not in preview.json() and "device_id" not in preview.json()
            body = {**CAMERA, "persist": True}
            assert (await client.post(REGISTER, json=body)).status_code == 503
            for change in (
                {"camera_id": " camera"},
                {"field_id": "x" * 51},
                {"name_ar": " "},
                {"capture_interval_min": True},
                {"capture_interval_min": 0},
                {"persist": "true"},
                {"tenant_id": str(uuid4())},
            ):
                assert (await client.post(REGISTER, json={**body, **change})).status_code == 422
            for headers in (
                {"X-Tenant-ID": str(uuid4())},
                [("X-Tenant-ID", user.tenant_id), ("X-Tenant-ID", str(uuid4()))],
            ):
                assert (await client.post(REGISTER, json=body, headers=headers)).status_code == 403

    asyncio.run(scenario())


@pytest.mark.integration
@pytest.mark.skipif(
    not os.getenv("TEST_DATABASE_URL") or not os.getenv("TEST_DATABASE_ADMIN_URL"),
    reason="disposable PostgreSQL with v346, a restricted platform role and a fixture owner",
)
def test_camera_owner_registration_with_live_scope_and_concurrent_replay(camera_app, monkeypatch):
    import asyncpg

    runtime, user, client = camera_app
    tenant = user.tenant_id
    field, second, foreign = (str(uuid4()) for _ in range(3))
    farm = uuid4().hex
    body = {**CAMERA, "persist": True, "field_id": field}

    # v346 only accepts the platform caller. Avoid changing privileges of the
    # shared test account, including during a concurrent proof.
    role = "camera_" + uuid4().hex
    password = secrets.token_hex(32)

    async def scenario(admin):
        for field_id, owner in ((field, tenant), (second, tenant), (foreign, str(uuid4()))):
            fid = uuid4().hex if field_id == foreign else farm
            if field_id != second:
                await admin.execute(
                    "INSERT INTO farms(farm_id,tenant_id,name) VALUES ($1,$2,'camera test')",
                    fid,
                    owner,
                )
            await admin.execute(
                "INSERT INTO fields(field_id,tenant_id,name,farm_id) VALUES ($1,$2,$3,$4)",
                field_id,
                owner,
                f"camera-{field_id}",
                fid,
            )

        async with (
            client,
            asyncpg.create_pool(
                os.environ["TEST_DATABASE_URL"],
                user=role,
                password=password,
                min_size=1,
                max_size=3,
            ) as pool,
        ):
            assert await pool.fetchval("SELECT current_user") == role
            assert await pool.fetchval("SELECT row_security_active('iot_devices')")
            monkeypatch.setattr(runtime, "_DB_POOL", pool)
            assert (await client.post(REGISTER, json=body)).status_code == 404
            await admin.execute(
                """INSERT INTO farm_access_grants(tenant_id,user_id,farm_id,granted_by)
                   VALUES ($1,$2,$3,'test-owner')""",
                tenant,
                user.user_id,
                farm,
            )
            assert (
                await client.post(REGISTER, json={**body, "field_id": foreign})
            ).status_code == 404
            one, two = await asyncio.gather(*(client.post(REGISTER, json=body) for _ in range(2)))
            assert one.status_code == two.status_code == 200, (one.text, two.text)
            receipt = one.json()
            assert receipt == two.json()
            assert receipt["persisted"] is True and receipt["ml_auto_detection"] is False
            assert receipt["device_type"] == "camera" and receipt["tenant_id"] == tenant
            assert re.fullmatch("dev_[0-9a-f]{12}", receipt["device_id"])
            for key, value in body.items():
                if key != "persist":
                    assert receipt["camera"][key] == value
            for change in ({"field_id": second}, {"name_ar": "عين"}, {"capture_interval_min": 15}):
                assert (await client.post(REGISTER, json={**body, **change})).status_code == 409
            devices = await admin.fetch(
                "SELECT device_id, field_id, type, name, status FROM iot_devices WHERE tenant_id=$1",
                tenant,
            )
            assert [tuple(row) for row in devices] == [
                (receipt["device_id"], field, "camera", CAMERA["name_ar"], "unknown")
            ]
            commands = await admin.fetch(
                "SELECT result FROM commands WHERE tenant_id=$1 AND command_type='camera.register'",
                tenant,
            )
            assert [json.loads(row["result"]) for row in commands] == [receipt]
            await admin.execute(
                "UPDATE iot_devices SET field_id=$1 WHERE device_id=$2",
                second,
                receipt["device_id"],
            )
            assert (await client.post(REGISTER, json=body)).status_code == 409
            await admin.execute(
                "UPDATE farm_access_grants SET is_active=FALSE WHERE tenant_id=$1",
                tenant,
            )
            assert (await client.post(REGISTER, json=body)).status_code == 404

    async def test():
        admin = await asyncpg.connect(os.environ["TEST_DATABASE_ADMIN_URL"])
        try:
            await admin.execute(
                f"CREATE ROLE {role} LOGIN NOSUPERUSER NOBYPASSRLS NOINHERIT PASSWORD '{password}';"
            )
            try:
                await admin.execute(
                    f"GRANT USAGE ON SCHEMA public TO {role};"
                    f"GRANT SELECT ON fields, farms, farm_access_grants, iot_devices TO {role};"
                    f"GRANT SELECT, INSERT, UPDATE ON commands TO {role};"
                    f"GRANT sahool_r27_call_platform TO {role};"
                )
                await scenario(admin)
            finally:
                await admin.execute(f"DROP OWNED BY {role}; DROP ROLE {role}")
        finally:
            await admin.close()

    asyncio.run(test())
