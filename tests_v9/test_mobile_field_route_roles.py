"""Platform operators have no implicit access to a tenant's field routes."""

from uuid import uuid4

import pytest
from api import platform_runtime
from api.routers import fields
from core.canonical_schemas import UserRole, UserSchema
from fastapi import FastAPI
from httpx import ASGITransport, AsyncClient

pytestmark = [pytest.mark.unit, pytest.mark.security, pytest.mark.asyncio]


@pytest.mark.parametrize(
    ("method", "path"),
    [
        ("GET", ""),
        ("GET", "/test-field/history"),
        ("POST", "/validate-geometry"),
        ("POST", "/test-field/timeline"),
        ("POST", "/test-field/walk-plan"),
        ("POST", "/test-field/walk-plan/pdf"),
        ("POST", "/test-field/zones"),
    ],
)
async def test_platform_operator_cannot_read_tenant_field_routes(method, path):
    # A syntactically valid login alone must not expose these handlers. The
    # permission dependency runs before work, including body validation.
    app = FastAPI()
    app.include_router(fields.router)
    operator = UserSchema(str(uuid4()), str(uuid4()), UserRole.PLATFORM_ADMIN, "operator")
    headers = {"Authorization": "Bearer " + platform_runtime.create_token(operator)}
    async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
        result = await client.request(method, "/api/v1/fields" + path, headers=headers)
    assert result.status_code == 403
    assert "field:view" in result.json()["detail"]
