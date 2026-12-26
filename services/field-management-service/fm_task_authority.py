"""The owner's task authority for platform-originated field tasks (DATA-01, PR-1).

``field_tasks`` belongs to this service, but the platform still creates tasks (from a weather
operation plan and from a work order) and updates them (``PATCH /api/v1/tasks/{id}``) with its own
SQL. This module gives those writes an owner API, so that PR-2 can delegate them:

* ``POST  /internal/field-tasks/tasks`` creates one task. ``Idempotency-Key`` is required: an
  exact replay returns the stored task (200, ``replayed``) and writes nothing; the same key with
  another request is 409. An optional point (``lat``/``lon``) must lie inside the field's stored
  geometry (PostGIS ``ST_Covers``), as the weather route requires today.
* ``PATCH /internal/field-tasks/tasks/{task_id}`` updates status, completion time, actual cost,
  photo and notes under the shared transition table (``shared/field_task_rules.py``), applied in
  the ``UPDATE``'s own condition. A request that changes nothing writes nothing. An optional
  ``expected_updated_at`` is a row version: a task changed since then answers 409.

Every committed create or change writes one row in ``field_task_event_outbox`` (v315) in the same
transaction; ``GET /events`` and ``POST /events/ack`` serve that outbox to the relay (``TASK_CREATED`` / ``TASK_UPDATED``, keyed by the task version). The events table
belongs to the platform, so a platform relay moves these rows into it (PR-2): a task write and its
event commit or roll back together, and a replay never adds a second event.

The routes use main.py's ``_require_tenant`` (service token and tenant assertion), as the scouting
routes do; the caller's identity (``actor_ref``) is recorded with the event.
"""

from __future__ import annotations

import hashlib
import json
from collections.abc import Awaitable, Callable
from datetime import UTC, date, datetime, timedelta
from decimal import Decimal
from typing import Any
from uuid import UUID

from fastapi import APIRouter, Depends, Header, HTTPException, Response
from fm_gateway import refuse_unbound_advice
from pydantic import AwareDatetime, BaseModel, Field

from shared.ai.advice_audit_receipt import KeepsUndeclaredKeys
from shared.field_task_rules import TASK_STATUSES, task_allowed_sources, task_transition_allowed

COLUMNS = (
    "task_id, field_id, task_type, priority, status, recommended_date, completed_at, assigned_to, "
    "estimated_duration_min, estimated_cost_usd, actual_cost_usd, notes, photo_url, "
    "source_event_type, source_agent, created_at, updated_at"
)
COMPLETED_AT_SKEW = timedelta(minutes=5)
#: Refusals by this service's own triggers on field_tasks (v275-v277: inspection close, evidence,
#: hand-off revisions, cost history) and 23505 (two writers taking one hand-off revision). They
#: are conflicts with the stored state, answered 409 with the SQLSTATE so a caller can name them.
TRIGGER_REFUSALS = frozenset({f"SH00{i}" for i in range(1, 9)} | {"23505"})


class TaskCreateRequest(KeepsUndeclaredKeys):
    field_id: str = Field(..., min_length=1, max_length=50)
    task_type: str = Field(..., min_length=1, max_length=50)
    priority: int = Field(3, ge=1, le=5)
    status: str = Field("pending", pattern="^(pending|in_progress)$")
    recommended_date: date | None = None
    estimated_duration_min: int | None = Field(None, ge=0, le=100000)
    estimated_cost_usd: Decimal | None = Field(None, ge=0, max_digits=10, decimal_places=2)
    assigned_to: str | None = Field(None, max_length=200)
    notes: str | None = Field(None, max_length=4000)
    source_event_type: str = Field(..., min_length=1, max_length=100)
    source_agent: str | None = Field(None, max_length=50)
    lat: float | None = Field(None, ge=-90, le=90)
    lon: float | None = Field(None, ge=-180, le=180)
    event_payload: dict[str, Any] = Field(default_factory=dict)


class TaskUpdateRequest(KeepsUndeclaredKeys):
    status: str | None = None
    completed_at: AwareDatetime | None = None
    actual_cost_usd: Decimal | None = Field(None, ge=0, max_digits=10, decimal_places=2)
    photo_url: str | None = Field(None, max_length=2000)
    notes: str | None = Field(None, max_length=4000)
    expected_updated_at: AwareDatetime | None = None
    #: The person the calling service acts for. This service's triggers read it as
    #: ``app.current_user_id`` (the cost history's changed_by, the inspection reopen record).
    acting_user_id: str | None = Field(None, max_length=200)


class TaskConflict(Exception):
    def __init__(self, code: str, detail: dict[str, Any] | None = None):
        super().__init__(code)
        self.code = code
        self.detail = detail or {}


class TaskNotFound(Exception):
    pass


def request_digest(req: TaskCreateRequest) -> str:
    body = req.model_dump(mode="json")
    return hashlib.sha256(json.dumps(body, sort_keys=True, ensure_ascii=False).encode()).hexdigest()


def view(row: Any) -> dict[str, Any]:
    out = dict(row)
    for key, value in list(out.items()):
        if isinstance(value, UUID):
            out[key] = str(value)
        elif isinstance(value, datetime | date):
            out[key] = value.isoformat()
        elif isinstance(value, Decimal):
            out[key] = str(value)
    return out


async def _outbox(conn, tenant: str, row: Any, event_type: str, payload: dict, actor: str | None):
    await conn.execute(
        "INSERT INTO field_task_event_outbox"
        " (tenant_id, task_id, event_type, task_updated_at, payload, actor_ref)"
        " VALUES ($1::uuid, $2::uuid, $3, $4::timestamptz, $5::jsonb, $6)",
        tenant,
        row["task_id"],
        event_type,
        row["updated_at"],
        json.dumps(payload, ensure_ascii=False, default=str),
        actor,
    )


async def _made_from(conn, task_id) -> dict[str, str]:
    """The decision the task was created from, as its request named it (its TASK_CREATED row)."""
    decision = await conn.fetchval(
        "SELECT payload->>'decision_id' FROM field_task_event_outbox"
        " WHERE task_id = $1::uuid AND event_type = 'TASK_CREATED'",
        task_id,
    )
    return {"decision_id": decision} if decision else {}


async def store_create(conn, tenant, req: TaskCreateRequest, key, digest, actor):
    """Insert the task and its TASK_CREATED outbox row, or return an exact replay's task.

    The stored task's ``decision_id``, when its request named one, is part of a replay and of the
    refusal of another request under the same key: the caller learns which decision it stands on.
    """
    await refuse_unbound_advice(req, producer=req.source_agent)
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"field-task:{tenant}:{key}"
    )
    row = await conn.fetchrow(
        f"SELECT {COLUMNS}, scouting_request_digest FROM field_tasks"
        " WHERE tenant_id=$1::uuid AND scouting_idempotency_key=$2",
        tenant,
        key,
    )
    if row is not None:
        stored = dict(row)
        if str(stored.pop("scouting_request_digest") or "") != digest:
            raise TaskConflict(
                "idempotency_key_reused_with_different_request",
                await _made_from(conn, stored["task_id"]),
            )
        return view(stored) | await _made_from(conn, stored["task_id"]), True
    place = await conn.fetchrow(
        "SELECT geom IS NOT NULL AS has_geometry,"
        " CASE WHEN $3::float8 IS NULL THEN NULL"
        "      ELSE ST_Covers(geom, ST_SetSRID(ST_MakePoint($4::float8, $3::float8), 4326)) END"
        " AS covers FROM fields WHERE tenant_id=$1::uuid AND field_id=$2",
        tenant,
        req.field_id,
        req.lat,
        req.lon,
    )
    if place is None:
        raise TaskNotFound(req.field_id)
    if req.lat is not None or req.lon is not None:
        if req.lat is None or req.lon is None:
            raise TaskConflict("point_needs_lat_and_lon")
        if not place["has_geometry"]:
            raise TaskConflict("field_has_no_geometry")
        if not place["covers"]:
            raise TaskConflict("point_outside_field")
    row = await conn.fetchrow(
        f"""INSERT INTO field_tasks
               (tenant_id, field_id, task_type, priority, status, recommended_date,
                estimated_duration_min, estimated_cost_usd, assigned_to, notes,
                source_event_type, source_agent, scouting_idempotency_key,
                scouting_request_digest, requested_by_service)
            VALUES ($1::uuid, $2, $3, $4, $5, $6, COALESCE($7, 60), $8, $9, $10, $11, $12,
                    $13, $14, $15)
            RETURNING {COLUMNS}""",
        tenant,
        req.field_id,
        req.task_type,
        req.priority,
        req.status,
        req.recommended_date,
        req.estimated_duration_min,
        req.estimated_cost_usd,
        req.assigned_to,
        req.notes,
        req.source_event_type,
        req.source_agent,
        key,
        digest,
        actor,
    )
    task = view(row)
    await _outbox(
        conn,
        tenant,
        row,
        "TASK_CREATED",
        {"field_id": req.field_id, "source": req.source_event_type, **req.event_payload},
        actor,
    )
    return task, False


def _update_sql(req: TaskUpdateRequest, task_id: str, now: datetime):
    if req.status is not None and req.status not in TASK_STATUSES:
        raise TaskConflict("unknown_task_status")
    if req.completed_at is not None:
        if req.status != "completed":
            raise TaskConflict("completed_at_needs_status_completed")
        if req.completed_at > now + COMPLETED_AT_SKEW:
            raise TaskConflict("completed_at_in_the_future")
    sets, vals, changed, stamp = [], [], {}, []

    def bind(column, value):
        vals.append(value)
        sets.append(f"{column} = ${len(vals)}")
        changed[column] = len(vals)

    if req.status is not None:
        bind("status", req.status)
        if req.status == "completed" and req.completed_at is not None:
            bind("completed_at", req.completed_at)
        elif req.status == "completed":
            sets.append(
                "completed_at = CASE WHEN status = 'completed' AND completed_at IS NOT NULL"
                " THEN completed_at ELSE clock_timestamp() END"
            )
            stamp.append("completed_at IS NULL")
        elif req.status in ("pending", "in_progress"):
            sets.append("completed_at = NULL")
            stamp.append("completed_at IS NOT NULL")
    if req.actual_cost_usd is not None:
        bind("actual_cost_usd", req.actual_cost_usd)
    if req.photo_url is not None:
        bind("photo_url", req.photo_url)
    if req.notes is not None:
        bind("notes", req.notes)
    if not changed:
        raise TaskConflict("nothing_to_update")
    sets.append("updated_at = clock_timestamp()")
    differs = " OR ".join([f"{c} IS DISTINCT FROM ${i}" for c, i in changed.items()] + stamp)
    vals.append(task_id)
    where = f"task_id = ${len(vals)}::uuid"
    if req.status is not None:
        vals.append(task_allowed_sources(req.status))
        where += f" AND COALESCE(status, 'pending') = ANY(${len(vals)}::text[])"
    if req.expected_updated_at is not None:
        vals.append(req.expected_updated_at)
        where += f" AND updated_at = ${len(vals)}"
    update = (
        f"UPDATE field_tasks SET {', '.join(sets)} WHERE {where} AND ({differs}) "
        f"RETURNING {COLUMNS}"
    )
    return update, vals, sorted(changed), differs, where


async def store_update(conn, tenant, task_id: str, req: TaskUpdateRequest, actor, now=None):
    """Apply the change under the transition rule; write TASK_UPDATED only if a row changed.

    It runs in its own transaction (a savepoint inside the caller's), so the acting user's
    transaction-local GUC reaches the triggers that read it in every caller.
    """
    await refuse_unbound_advice(req, unless=req.status == "cancelled")
    async with conn.transaction():
        now = now or datetime.now(UTC)
        update, vals, changed, differs, where = _update_sql(req, task_id, now)
        if req.acting_user_id:
            await conn.execute(
                "SELECT set_config('app.current_user_id', $1, true)", req.acting_user_id
            )
        current = await conn.fetchrow(
            f"SELECT {COLUMNS} FROM field_tasks WHERE task_id = $1::uuid FOR UPDATE", task_id
        )
        if current is None:
            raise TaskNotFound(task_id)
        try:
            row = await conn.fetchrow(update, *vals)
        except Exception as exc:
            state = getattr(exc, "sqlstate", None)
            if state in TRIGGER_REFUSALS:
                raise TaskConflict("trigger_refused", {"sqlstate": state}) from exc
            raise
        if row is not None:
            task = view(row)
            await _outbox(
                conn,
                tenant,
                row,
                "TASK_UPDATED",
                # The platform's TASK_UPDATED payload, unchanged (its former _task_updated_payload):
                # updated_at, the row version, tells two real same-day edits apart for the dedup key.
                {
                    "status": task["status"],
                    "field_id": task["field_id"],
                    "changed_fields": changed,
                    "updated_at": row["updated_at"].isoformat(),
                },
                actor,
            )
            return task, True
        # No row changed: an exact replay, a stale version, or a refused transition.
        if req.expected_updated_at is not None and current["updated_at"] != req.expected_updated_at:
            raise TaskConflict("task_changed_since_read", {"updated_at": current["updated_at"]})
        if req.status is not None and not task_transition_allowed(current["status"], req.status):
            raise TaskConflict(
                "illegal_task_transition",
                {"from": current["status"] or "pending", "to": req.status},
            )
        return view(current), False


async def store_pending_events(conn, limit: int = 100) -> list[dict[str, Any]]:
    """The tenant's undelivered task events, oldest first (RLS scopes them to the tenant)."""
    rows = await conn.fetch(
        "SELECT event_id, task_id, event_type, task_updated_at, payload, actor_ref, created_at"
        " FROM field_task_event_outbox WHERE delivered_at IS NULL"
        " ORDER BY created_at, event_id LIMIT $1",
        limit,
    )
    out = []
    for row in rows:
        item = view(row)
        item["payload"] = (
            json.loads(row["payload"]) if isinstance(row["payload"], str) else row["payload"]
        )
        out.append(item)
    return out


async def store_ack_events(conn, event_ids: list[UUID]) -> int:
    """Mark events delivered once the platform has written them; a repeated ack changes nothing."""
    rows = await conn.fetch(
        "UPDATE field_task_event_outbox SET delivered_at = clock_timestamp(), attempts = attempts + 1"
        " WHERE event_id = ANY($1::uuid[]) AND delivered_at IS NULL RETURNING event_id",
        [str(e) for e in event_ids],
    )
    return len(rows)


class EventAck(BaseModel):
    event_ids: list[UUID] = Field(..., min_length=1, max_length=500)


Connect = Callable[[], Awaitable[Any]]


async def _in_tenant_tx(connect: Connect, tenant: str, work):
    conn = None
    try:
        conn = await connect()
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
            return await work(conn)
    finally:
        if conn is not None:
            await conn.close()


def _conflict(exc: TaskConflict) -> HTTPException:
    status = (
        422
        if exc.code
        in {
            "unknown_task_status",
            "nothing_to_update",
            "completed_at_needs_status_completed",
            "completed_at_in_the_future",
            "point_needs_lat_and_lon",
        }
        else 409
    )
    return HTTPException(status, {"code": exc.code, **{k: str(v) for k, v in exc.detail.items()}})


#: The only caller of these routes. Other callers of this service (vegetation, video, the BFF,
#: local-ai-rag) hold the same service token, but none of them may create or change a task, ack
#: the platform's events or name the acting user. In production the tenant assertion binds
#: ``X-Service-Name`` to the signing caller, so the name cannot be borrowed.
TASK_AUTHORITY_CALLERS = frozenset({"sahool-platform"})


def build_router(require_tenant: Callable[..., str], connect: Connect) -> APIRouter:
    router = APIRouter(prefix="/internal/field-tasks")

    def require_platform_tenant(
        tenant: str = Depends(require_tenant),
        x_service_name: str | None = Header(None, alias="X-Service-Name"),
    ) -> str:
        """The tenant, once the caller is checked and is the platform (403 otherwise)."""
        if (x_service_name or "").strip() not in TASK_AUTHORITY_CALLERS:
            raise HTTPException(403, "caller may not use the field task authority")
        return tenant

    @router.post("/tasks")
    async def create_task(
        req: TaskCreateRequest,
        response: Response,
        idempotency_key: str | None = Header(None, alias="Idempotency-Key"),
        x_service_name: str | None = Header(None, alias="X-Service-Name"),
        tenant: str = Depends(require_platform_tenant),
    ):
        key = (idempotency_key or "").strip()
        if not 16 <= len(key) <= 128:
            raise HTTPException(400, "Idempotency-Key required (16-128 characters)")
        tid = str(UUID(tenant))
        actor = (x_service_name or "").strip() or None
        digest = request_digest(req)
        try:
            task, replayed = await _in_tenant_tx(
                connect, tid, lambda conn: store_create(conn, tid, req, key, digest, actor)
            )
        except HTTPException:
            raise
        except TaskConflict as exc:
            raise _conflict(exc) from None
        except TaskNotFound:
            raise HTTPException(404, "field not found for this tenant") from None
        except Exception as exc:  # noqa: BLE001 - a store failure is the documented 503
            raise HTTPException(503, "field task store unavailable") from exc
        response.status_code = 200 if replayed else 201
        return {"persisted": True, "replayed": replayed, "task": task}

    @router.patch("/tasks/{task_id}")
    async def update_task(
        task_id: UUID,
        req: TaskUpdateRequest,
        x_service_name: str | None = Header(None, alias="X-Service-Name"),
        tenant: str = Depends(require_platform_tenant),
    ):
        tid = str(UUID(tenant))
        actor = (x_service_name or "").strip() or None
        try:
            task, written = await _in_tenant_tx(
                connect, tid, lambda conn: store_update(conn, tid, str(task_id), req, actor)
            )
        except HTTPException:
            raise
        except TaskConflict as exc:
            raise _conflict(exc) from None
        except TaskNotFound:
            raise HTTPException(404, "task not found for this tenant") from None
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(503, "field task store unavailable") from exc
        return {"written": written, "task": task}

    @router.get("/events")
    async def pending_events(limit: int = 100, tenant: str = Depends(require_platform_tenant)):
        """For the platform relay (PR-2): this tenant's undelivered task events."""
        tid = str(UUID(tenant))
        limit = max(1, min(int(limit), 500))
        try:
            events = await _in_tenant_tx(connect, tid, lambda c: store_pending_events(c, limit))
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(503, "field task store unavailable") from exc
        return {"events": events}

    @router.post("/events/ack")
    async def ack_events(req: EventAck, tenant: str = Depends(require_platform_tenant)):
        """The relay wrote these events into the platform's events table."""
        tid = str(UUID(tenant))
        try:
            acked = await _in_tenant_tx(connect, tid, lambda c: store_ack_events(c, req.event_ids))
        except Exception as exc:  # noqa: BLE001
            raise HTTPException(503, "field task store unavailable") from exc
        return {"acknowledged": acked}

    return router
