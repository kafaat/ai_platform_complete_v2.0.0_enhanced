"""Live tests' stand-in for the HTTP hop to field-management-service (DATA-01 PR-2).

The platform calls the owner of ``field_tasks`` over HTTP (``api.routers.tasks._owner_call``). In a
live test the owner's real store functions (``fm_task_authority``) run instead, on their own
connection to the same database, in the tenant's transaction, as the owner's route would. Only the
HTTP framing and the token/assertion check are skipped; both have their own tests.
"""

from __future__ import annotations

import importlib.util
import sys
from pathlib import Path
from uuid import UUID

ROOT = Path(__file__).resolve().parents[1]


def _owner_module():
    name = "fm_task_authority_inprocess"
    if name in sys.modules:
        return sys.modules[name]
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    service = ROOT / "services/field-management-service"
    if str(service) not in sys.path:
        sys.path.append(str(service))  # its flat modules (fm_gateway), after the platform's
    spec = importlib.util.spec_from_file_location(name, service / "fm_task_authority.py")
    module = importlib.util.module_from_spec(spec)
    sys.modules[name] = module
    spec.loader.exec_module(module)
    return module


def install(monkeypatch, dsn: str, role: str | None = None):
    """Route the platform's owner calls to the owner's store functions on ``dsn``."""
    import asyncpg
    from api.routers import tasks as client

    fa = _owner_module()

    async def call(method, path, tenant_id, *, body=None, params=None, key=None):
        conn = await asyncpg.connect(dsn)
        try:
            if role:
                await conn.execute(f'SET ROLE "{role}"')
            async with conn.transaction():
                await conn.execute(
                    "SELECT set_config('app.current_tenant', $1, true)", str(tenant_id)
                )
                if method == "POST" and path == client.OWNER_TASKS_PATH:
                    req = fa.TaskCreateRequest(**body)
                    task, replayed = await fa.store_create(
                        conn, str(tenant_id), req, key, fa.request_digest(req), client.OWNER_CALLER
                    )
                    return {"persisted": True, "replayed": replayed, "task": task}
                if method == "PATCH" and path.startswith(client.OWNER_TASKS_PATH + "/"):
                    task_id = path.rsplit("/", 1)[1]
                    task, written = await fa.store_update(
                        conn,
                        str(tenant_id),
                        task_id,
                        fa.TaskUpdateRequest(**body),
                        client.OWNER_CALLER,
                    )
                    return {"written": written, "task": task}
                if method == "GET" and path == client.OWNER_EVENTS_PATH:
                    return {
                        "events": await fa.store_pending_events(
                            conn, (params or {}).get("limit", 100)
                        )
                    }
                if method == "POST" and path == client.OWNER_ACK_PATH:
                    ids = [UUID(str(e)) for e in body["event_ids"]]
                    return {"acknowledged": await fa.store_ack_events(conn, ids)}
                raise AssertionError(f"unexpected owner call {method} {path}")
        except fa.TaskConflict as exc:
            status = 422 if exc.code in {"unknown_task_status", "nothing_to_update"} else 409
            raise client.TaskOwnerRefused(
                status, {"code": exc.code, **{k: str(v) for k, v in exc.detail.items()}}
            ) from None
        except fa.TaskNotFound:
            raise client.TaskOwnerRefused(404, "not found for this tenant") from None
        finally:
            await conn.close()

    monkeypatch.setattr(client, "_owner_call", call)
    return fa
