"""Authenticated, field-scoped what-if calculations backed by AgriAI."""

from __future__ import annotations

import asyncio
import json
import os
from typing import Annotated
from urllib.parse import quote

import httpx
import main
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.concurrency import run_in_threadpool
from fastapi.responses import JSONResponse, Response

router = APIRouter()

_COMMON_INPUTS = {"weather", "soil", "agromanagement"}
_OPERATIONS = {
    "simulate": _COMMON_INPUTS | {"crop"},
    "plan": _COMMON_INPUTS | {"candidates"},
}
_MAX_BODY_BYTES = 1 << 20
_MAX_BODY_READ_S = 5
_OWNER_TIMEOUT_S = 5
_ENGINE_TIMEOUT_S = 20

_ScopeID = Annotated[str, Query(pattern=r"^[a-zA-Z0-9_][a-zA-Z0-9_.:-]*$", max_length=50)]


def _unique_pairs(pairs: list[tuple[str, object]]) -> dict[str, object]:
    result: dict[str, object] = {}
    for key, value in pairs:
        if key in result:
            raise ValueError("duplicate key")
        result[key] = value
    return result


def _invalid_constant(_: str) -> None:
    raise ValueError("nonfinite JSON constant")


def _validate_scenario(body: bytes, operation: str) -> None:
    try:
        inputs = json.loads(
            body.decode("utf-8"), object_pairs_hook=_unique_pairs, parse_constant=_invalid_constant
        )
    except (ValueError, RecursionError) as exc:
        raise HTTPException(422, "agriai_invalid_json") from exc
    if not isinstance(inputs, dict) or not inputs.keys() <= _OPERATIONS[operation]:
        raise HTTPException(422, "agriai_invalid_scenario_inputs")


async def _read_scenario(request: Request, operation: str) -> bytes:
    media_type = request.headers.get("content-type", "").split(";", 1)[0].strip().lower()
    encoding = request.headers.get("content-encoding", "identity").strip().lower()
    if media_type != "application/json" or encoding != "identity":
        raise HTTPException(415, "agriai_json_required")
    body = bytearray()
    try:
        async with asyncio.timeout(_MAX_BODY_READ_S):
            async for chunk in request.stream():
                if len(body) + len(chunk) > _MAX_BODY_BYTES:
                    raise HTTPException(413, "agriai_request_too_large")
                body.extend(chunk)
    except TimeoutError as exc:
        raise HTTPException(408, "agriai_request_timeout") from exc
    raw = bytes(body)
    await run_in_threadpool(_validate_scenario, raw, operation)
    return raw


async def _require_owner_scope(
    client: httpx.AsyncClient, scope: dict[str, str], bearer: str, agent_token: str
) -> None:
    path = f"/internal/fields/{quote(scope['field_id'], safe='')}/state"
    headers = main._platform_tenant_headers(scope["tenant_id"], path, bearer=bearer)
    if headers is None:
        raise HTTPException(503, "agriai_authorization_unavailable")
    try:
        async with asyncio.timeout(_OWNER_TIMEOUT_S):
            owner = await client.get(
                f"{main.PLATFORM_URL.rstrip('/')}{path}",
                params={"tenant_id": scope["tenant_id"], "agriai_farm_id": scope["farm_id"]},
                headers={**headers, "X-Agent-Token": agent_token},
            )
        if owner.status_code in {401, 403, 404}:
            raise HTTPException(owner.status_code, "agriai_field_access_denied")
        owner.raise_for_status()
        if owner.json() != {"status": "authorized", **scope}:
            raise ValueError("unexpected field authorization")
    except (httpx.HTTPError, TimeoutError, ValueError) as exc:
        raise HTTPException(503, "agriai_authorization_unavailable") from exc


@router.post("/v1/agriai/{operation}")
async def evaluate_agriai_scenario(
    request: Request,
    operation: str,
    field_id: _ScopeID,
    farm_id: _ScopeID,
    user: dict = Depends(main._get_current_user),
) -> Response:
    """Only simulate and plan. Inputs are hypothetical and cannot supply owner evidence."""
    if operation not in _OPERATIONS:
        raise HTTPException(404, "agriai_operation_not_found")
    if (
        len(request.query_params.getlist("field_id")) != 1
        or len(request.query_params.getlist("farm_id")) != 1
    ):
        raise HTTPException(422, "agriai_ambiguous_scope")
    bearer, tenant_id, user_id = (user.get(key) for key in ("_mcp_bearer", "tenant_id", "sub"))
    if not all(isinstance(value, str) and value for value in (bearer, tenant_id, user_id)):
        raise HTTPException(401, "agriai_actor_required")
    agent_token = os.getenv("SAHOOL_AGENT_TOKEN", "")
    if not agent_token:
        raise HTTPException(503, "agriai_service_unavailable")
    scope = {
        "tenant_id": tenant_id,
        "user_id": user_id,
        "farm_id": farm_id,
        "field_id": field_id,
    }

    raw = await _read_scenario(request, operation)
    async with httpx.AsyncClient(
        timeout=_ENGINE_TIMEOUT_S, trust_env=False, follow_redirects=False
    ) as client:
        await _require_owner_scope(client, scope, bearer, agent_token)
        engine_url = os.getenv("AGRIAI_ENGINE_URL", "http://sahool-agriai-engine:8000").rstrip("/")
        try:
            async with asyncio.timeout(_ENGINE_TIMEOUT_S):
                result = await client.post(
                    f"{engine_url}/v1/{operation}",
                    headers={"X-Agent-Token": agent_token, "Content-Type": "application/json"},
                    content=raw,
                )
        except (httpx.TimeoutException, TimeoutError) as exc:
            raise HTTPException(504, "agriai_engine_timeout") from exc
        except httpx.HTTPError as exc:
            raise HTTPException(502, "agriai_engine_unavailable") from exc

    headers = {"Cache-Control": "no-store"}
    if result.status_code in {408, 413, 422, 503, 504}:
        if retry_after := result.headers.get("retry-after"):
            headers["Retry-After"] = retry_after
        return Response(result.content, result.status_code, headers, media_type="application/json")
    if result.status_code != 200:
        raise HTTPException(502, "agriai_engine_unavailable")
    try:
        output = result.json()
        if not isinstance(output, dict):
            raise ValueError("unexpected engine output")
        return JSONResponse(
            {"scope": scope, "basis": "caller_scenario", "actionable": False, "result": output},
            headers=headers,
        )
    except ValueError as exc:
        raise HTTPException(502, "agriai_invalid_engine_output") from exc
