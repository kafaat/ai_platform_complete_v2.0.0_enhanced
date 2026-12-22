"""The platform's calls to the owner of ``field_tasks`` (DATA-01 PR-2).

field-management-service owns ``field_tasks`` and keeps each task change's domain event in its
outbox (v315, ADR-0044). The platform no longer writes the table: it creates and updates tasks
through the owner's routes, and :func:`relay_task_events` moves the owner's outbox rows into the
platform's ``events`` table, idempotently (the event's id is the outbox row's id), then acks them.

Every call carries the shared service token and a tenant assertion signed as ``sahool-platform``
(``FIELD_SERVICE_TENANT_ASSERTION_KEY``), like the other callers of that service. Any failure is a
:class:`TaskOwnerUnavailable` (503 at the route), never a silent local write.
"""

from __future__ import annotations

import os
import uuid
from typing import Any

import httpx

from shared.security.service_tenant_assertion import TenantAssertionError, create_tenant_assertion

CALLER = "sahool-platform"
TASKS_PATH = "/internal/field-tasks/tasks"
EVENTS_PATH = "/internal/field-tasks/events"
ACK_PATH = "/internal/field-tasks/events/ack"


class TaskOwnerUnavailable(RuntimeError):
    """The owner could not be reached or refused for a reason other than the request itself."""


class TaskOwnerRefused(Exception):
    """The owner answered 4xx: ``status`` and ``detail`` pass through to the caller's route."""

    def __init__(self, status: int, detail: Any):
        super().__init__(status)
        self.status, self.detail = status, detail


def _base_url() -> str:
    url = os.getenv("FIELD_SERVICE_URL", "").rstrip("/")
    if not url:
        raise TaskOwnerUnavailable("field_task_owner_not_configured")
    return url


def _headers(tenant_id: str, method: str, path: str, idempotency_key: str | None = None):
    token = os.getenv("SAHOOL_AGENT_TOKEN", "")
    key = os.getenv("FIELD_SERVICE_TENANT_ASSERTION_KEY", "")
    if not token or not key:
        raise TaskOwnerUnavailable("field_task_owner_credentials_missing")
    request_id = str(uuid.uuid4())
    try:
        assertion = create_tenant_assertion(
            key,
            CALLER,
            str(tenant_id),
            key_id=os.getenv("FIELD_SERVICE_TENANT_ASSERTION_KEY_ID", "current"),
            method=method,
            path=path,
            request_id=request_id,
        )
    except TenantAssertionError as exc:
        raise TaskOwnerUnavailable("field_task_owner_assertion_failed") from exc
    headers = {
        "X-Agent-Token": token,
        "X-Service-Name": CALLER,
        "X-Tenant-Id": str(tenant_id),
        "X-Request-Id": request_id,
        "X-Tenant-Assertion": assertion,
    }
    if idempotency_key:
        headers["Idempotency-Key"] = idempotency_key
    return headers


async def _call(method: str, path: str, tenant_id: str, *, body=None, params=None, key=None):
    url = _base_url() + path
    headers = _headers(tenant_id, method, path, key)
    try:
        async with httpx.AsyncClient(timeout=15.0, trust_env=False) as client:
            resp = await client.request(method, url, json=body, params=params, headers=headers)
    except httpx.HTTPError as exc:
        raise TaskOwnerUnavailable("field_task_owner_unreachable") from exc
    if resp.status_code in (200, 201):
        return resp.json()
    if 400 <= resp.status_code < 500 and resp.status_code not in (401, 403):
        try:
            detail = resp.json().get("detail")
        except ValueError:
            detail = None
        raise TaskOwnerRefused(resp.status_code, detail)
    raise TaskOwnerUnavailable(f"field_task_owner_http_{resp.status_code}")


def task_row(task: dict) -> dict:
    """The owner's JSON task as the row shape ``platform_runtime._row_to_task`` reads."""
    from datetime import date, datetime
    from decimal import Decimal

    row = dict(task)
    for key in ("completed_at", "created_at", "updated_at"):
        if isinstance(row.get(key), str):
            row[key] = datetime.fromisoformat(row[key])
    if isinstance(row.get("recommended_date"), str):
        row["recommended_date"] = date.fromisoformat(row["recommended_date"])
    for key in ("estimated_cost_usd", "actual_cost_usd"):
        if isinstance(row.get(key), str):
            row[key] = Decimal(row[key])
    return row


async def create_task(tenant_id: str, body: dict, idempotency_key: str) -> dict:
    """Create through the owner; the same key and body replay the stored task."""
    return await _call("POST", TASKS_PATH, tenant_id, body=body, key=idempotency_key)


async def update_task(tenant_id: str, task_id: str, body: dict) -> dict:
    path = f"{TASKS_PATH}/{task_id}"
    return await _call("PATCH", path, tenant_id, body=body)


async def relay_task_events(conn, tenant_id: str, *, limit: int = 100) -> dict:
    """Copy the tenant's pending owner events into ``events``, then ack them at the owner.

    Each event goes through the platform's own ``EventBus.emit`` (``emit_event``), so it reaches
    every consumer a task event reached before. Its dedup key is fixed: the payload carries the
    owner's event id and ``occurred_at`` is the owner's commit time, so a relay that crashed after
    inserting and before acking inserts nothing the second time (``was_duplicate``).
    """
    from datetime import datetime

    from api.event_bus import EventBus, EventSource, EventType
    from api.platform_runtime import get_pool

    pending = (await _call("GET", EVENTS_PATH, tenant_id, params={"limit": limit}))["events"]
    if not pending:
        return {"relayed": 0, "duplicates": 0, "acknowledged": 0}
    bus = EventBus(get_pool(), conn=conn)
    written = duplicates = 0
    for event in pending:
        emitted = await bus.emit(
            event_type=EventType[event["event_type"]],
            entity_type="task",
            entity_id=event["task_id"],
            tenant_id=str(tenant_id),
            payload={
                **event["payload"],
                "owner_event_id": event["event_id"],
                "task_updated_at": event["task_updated_at"],
            },
            source=EventSource.SYSTEM,
            actor_id=event.get("actor_ref") or CALLER,
            occurred_at=datetime.fromisoformat(event["created_at"]),
        )
        duplicates += emitted.was_duplicate
        written += not emitted.was_duplicate
    acked = await _call(
        "POST", ACK_PATH, tenant_id, body={"event_ids": [e["event_id"] for e in pending]}
    )
    return {"relayed": written, "duplicates": duplicates, "acknowledged": acked["acknowledged"]}
