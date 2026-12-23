"""The weather-plan task, written by the owner of field tasks (DATA-01).

Moved out of ``api.routers.weather`` (router size ratchet); the behaviour is unchanged.
"""

from __future__ import annotations

from fastapi import HTTPException

from api.idempotency import request_digest


def weather_task_key(req, idem: str | None, day: str) -> str:
    """One owner key per request, the same for each of its retries.

    The client's ``Idempotency-Key`` tells its requests apart; without one, the recommended day
    does (the same request for another day is another task). The request's own fields are part of
    the key either way; nothing taken from the forecast is, except that day.
    """
    body = req.model_dump(mode="json", exclude={"dry_run"})
    return "weather-plan:" + request_digest({"request": (idem or "").strip() or day, **body})


async def create_weather_task(conn, user, req, draft: dict, idem: str | None):
    """``(task row, replayed)`` for the task of ``req``, created by the owner.

    field-management-service writes the task and its TASK_CREATED event (its outbox, relayed into
    events) and checks the point again. It commits on its own, so the caller does this last inside
    its transaction: a failure before it leaves no task, and a failure here takes the platform's
    decision record back.
    """
    from api.routers import tasks as field_task_owner

    tenant = str(user.tenant_id)
    key = weather_task_key(req, idem, draft["recommended_date"])
    stored = None
    try:
        created = await field_task_owner.owner_create_task(
            tenant,
            {
                "field_id": draft["field_id"],
                "task_type": draft["task_type"],
                "priority": draft["priority"],
                "recommended_date": draft["recommended_date"],
                "estimated_duration_min": draft["estimated_duration_min"],
                "estimated_cost_usd": draft["estimated_cost_usd"],
                "assigned_to": draft["assigned_to"],
                "notes": draft["notes"],
                "source_event_type": draft["source_event_type"],
                "source_agent": draft["source_agent"],
                "lat": req.lat,
                "lon": req.lon,
                "event_payload": {
                    "source": "weather_operation_plan",
                    "operation": req.operation,
                },
            },
            idempotency_key=key,
        )
        replayed = created["replayed"]
    except field_task_owner.TaskOwnerRefused as refused:
        # The key covers the whole request, so a different body under it is the same request with
        # a newer forecast (notes, priority): the stored task answers it.
        detail = refused.detail if isinstance(refused.detail, dict) else {}
        if detail.get("code") == "idempotency_key_reused_with_different_request":
            stored = await field_task_owner.stored_owner_task(conn, user.tenant_id, key)
        if stored is None:
            raise HTTPException(status_code=refused.status, detail=refused.detail) from None
        replayed = True
    except field_task_owner.TaskOwnerUnavailable as unavailable:
        raise HTTPException(status_code=503, detail=str(unavailable)) from None
    await field_task_owner.relay_after_owner_write(tenant)
    return stored or field_task_owner.owner_task_row(created["task"]), replayed
