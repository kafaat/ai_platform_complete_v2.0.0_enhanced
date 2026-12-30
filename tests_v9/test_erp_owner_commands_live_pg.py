"""Service API and ERP routines with an isolated caller lacking application DML."""

from uuid import uuid4

import pytest
from api.phase12_marketplace_ecosystem import router
from api.service_token_auth import _require_service_token
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient
from test_owner_commands_live_pg import _caller

pytestmark = [pytest.mark.integration, pytest.mark.asyncio]
APP = "/marketplace/apps"


def manifest():
    return {
        "manifest": {
            "name": "probe-" + uuid4().hex,
            "author": "field",
            "version": "1",
            "permissions": ["field.read"],
            "entrypoint": "field-summary",
        }
    }


def transport(request):
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[_require_service_token] = lambda: True
    app.state.db_pool = request.app.state.db_pool
    return ASGITransport(app=app)


async def post(client, path, data, status=200):
    response = await client.post("/v1/ecosystem" + path, json=data)
    assert response.status_code == status, response.text
    if status == 200:
        assert response.json()["runtime_persistence"]["persisted"]
    return response.json()


async def test_owner_roundtrip_and_stable_identity_without_table_access():
    async with _caller() as (db, request, tenant, _, role):
        for table in (
            "marketplace_apps",
            "marketplace_installations",
            "webhook_subscriptions",
            "usage_metering_records",
        ):
            assert not await db.fetchval(
                "SELECT has_any_column_privilege($1::text,'INSERT,UPDATE')", table
            )
        async with AsyncClient(
            transport=transport(request), base_url="http://test", headers=request.headers
        ) as client:
            payload = manifest()
            app = await post(client, APP, payload)
            assert (await post(client, APP, payload))["runtime_persistence"] == app[
                "runtime_persistence"
            ]
            install = {"tenant_id": str(tenant), "app": app["app"], "installed_by": str(uuid4())}
            response = await post(client, "/marketplace/installations", install)
            assert response["installed"]
            hook = {
                "tenant_id": str(tenant),
                "url": "https://example.invalid/hooks",
                "secret_ref": "vault/field",
                "events": ["alert.created"],
            }
            await post(client, "/webhooks", hook)
            await post(client, "/webhooks", {**hook, "secret_ref": "other"}, 409)
            usage = {
                "tenant_id": str(tenant),
                "app_id": app["app"]["app_id"],
                "meter": "reports",
                "quantity": 1,
                "idempotency_key": "first",
            }
            original = await post(client, "/usage", usage)
            assert (await post(client, "/usage", usage))["runtime_persistence"] == original[
                "runtime_persistence"
            ]
            await post(client, "/usage", {**usage, "quantity": 5}, 409)
            await post(client, "/usage", {**usage, "app_id": "unknown"}, 404)
            await post(client, "/usage", {**usage, "tenant_id": str(uuid4())}, 409)
            assert await db.fetchval("SELECT current_user") == role


async def test_install_cannot_trust_submitted_copy_of_permissions():
    async with _caller() as (_, request, tenant, _, _):
        async with AsyncClient(
            transport=transport(request), base_url="http://test", headers=request.headers
        ) as client:
            app = (await post(client, APP, manifest()))["app"]
            app["manifest"]["permissions"].append("actuator.write")
            await post(
                client,
                "/marketplace/installations",
                {"tenant_id": str(tenant), "app": app, "installed_by": str(uuid4())},
                403,
            )


async def test_no_public_execution_or_unscoped_persistence():
    async with _caller(authorized=False) as (db, request, _, _, _):
        assert not await db.fetchval(
            "SELECT has_function_privilege('public.erp_marketplace_command(uuid,text,jsonb)','execute')"
        )
        async with AsyncClient(transport=transport(request), base_url="http://test") as client:
            await post(client, APP, manifest(), 400)
            client.headers.update(request.headers)
            await post(client, APP, manifest(), 403)
