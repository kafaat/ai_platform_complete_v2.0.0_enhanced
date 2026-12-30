"""Scoped device owner calls. Missing receipts never reach the soil adapter."""

import json

from core.platform_caller import platform_caller
from fastapi import HTTPException


async def device_command(conn, tenant, action, device_id, body):
    tenant = str(tenant)
    payload = json.dumps({**body, "tenant_id": tenant, "device_id": device_id}, allow_nan=False)
    try:
        async with platform_caller(conn, tenant):
            result = await conn.fetchval(
                "SELECT public.actuator_device_command($1::uuid,$2::text,$3::jsonb)",
                tenant,
                action,
                payload,
            )
    except Exception as exc:
        status = {
            "42501": 403,
            "P0002": 404,
            "22023": 422,
            "22001": 422,
            "22003": 422,
            "23505": 409,
        }.get(getattr(exc, "sqlstate", None))
        if status is None:
            raise
        raise HTTPException(status, "device_command_refused") from exc
    receipt = json.loads(result) if isinstance(result, str) else result
    if not isinstance(receipt, dict) or receipt.get("device_id") != device_id:
        raise HTTPException(503, "device_receipt_missing")
    return receipt
