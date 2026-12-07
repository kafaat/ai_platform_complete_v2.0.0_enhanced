import asyncio
from contextvars import ContextVar
from types import SimpleNamespace
from unittest.mock import AsyncMock, Mock

# main first: routers/p3_products.py imports main, and main registers every router while it
# loads. Importing the router first leaves main building its app from a half-initialised
# module, so the P3 routes go missing and test_soil_router_decomposition_guard fails.
import main  # noqa: F401
import pytest
from fastapi import HTTPException
from routers import p3_products as route


@pytest.mark.parametrize("operation", ["write", "read"])
@pytest.mark.parametrize("case", ["owned", "unknown", "foreign", "unavailable", "no_db"])
def test_p3_scope_requires_authoritative_target_owner(monkeypatch, operation, case):
    tenant = "synthetic-a"
    field = "pivot-a"
    pool = None if case == "no_db" else object()
    lookup = AsyncMock(return_value=tenant if case == "owned" else None)
    if case in ("foreign", "unavailable"):
        lookup.side_effect = HTTPException(403 if case == "foreign" else 503)
    latest = AsyncMock(return_value={"product_id": "historical"})
    monkeypatch.setattr(route.main, "_REQ_TENANT", ContextVar("test_tenant", default=tenant))
    monkeypatch.setattr(route.main, "_require_service_token", Mock())
    monkeypatch.setattr(route.main, "_require_field_tenant", lookup)
    monkeypatch.setattr(route.main, "_pool", pool)
    monkeypatch.setattr(route.p3_store, "latest", latest)

    async def invoke():
        if operation == "write":
            return await route._scope(
                field, SimpleNamespace(tenant_id=tenant, field_id=field), "token"
            )
        return await route._current(field, "token", "soil_analog_products", "not found")

    if case == "owned":
        assert asyncio.run(invoke()) == (
            tenant if operation == "write" else {"product_id": "historical"}
        )
        lookup.assert_awaited_once_with(field)
        if operation == "read":
            latest.assert_awaited_once_with(
                pool, table="soil_analog_products", tenant_id=tenant, field_id=field
            )
    else:
        with pytest.raises(HTTPException) as exc:
            asyncio.run(invoke())
        assert exc.value.status_code == (503 if case in ("unavailable", "no_db") else 403)
        latest.assert_not_awaited()
