"""RS-7 anti-corruption bridge to the owner of field tasks (field-management-service).

W1-20 (findings remote-7 / scout-5): the bridge used to POST ``/v1/tasks/scouting``, which no
service served, so every ground-verification request failed. field-management-service, the
owner of ``field_tasks``, now serves ``POST /internal/field-tasks/scouting`` (v282). It is a
service-to-service route, called the way this service already reads ``/internal/fields``
(vegetation_runtime.py): the shared service token, this service's name, the verified tenant and
a short-lived tenant assertion bound to the method, path and request id. The user's bearer token
is not forwarded: the owner never decodes a user JWT.

Fail closed: no URL, no token or no assertion key raises before any request; any reply that is
not a stored task (``persisted: true`` and a task id) raises too, so the anomaly never moves to
``verification_requested`` without a real task.
"""

from __future__ import annotations

import json
import os
import uuid
from dataclasses import dataclass
from typing import Any

import httpx

from shared.security.service_tenant_assertion import (
    TenantAssertionError,
    create_tenant_assertion,
)

SCOUTING_TASKS_PATH = "/internal/field-tasks/scouting"
CALLER = "vegetation-analysis-service"


class TaskAlreadyExists(RuntimeError):
    """The owner refused with 409 and named the task this anomaly already has.

    field-management keeps one scouting task per anomaly. ``anomaly_already_has_task`` confirms
    the task ref and its scope so the caller can attach it. The reason string stays
    ``task_service_rejected:409`` for callers that only read it.
    """

    def __init__(self, task_ref: str) -> None:
        super().__init__("task_service_rejected:409")
        self.task_ref = task_ref


def _normalize_task_ref(task_ref: Any) -> str | None:
    """``None`` for what names no task: a null must not become the task "None"."""
    ref = str(task_ref).strip() if type(task_ref) in (str, int) else ""
    if ref in ("", "urn:sahool:task:"):
        return None
    return ref if ref.startswith("urn:sahool:task:") else f"urn:sahool:task:{ref}"


def _task_reply(response: httpx.Response) -> dict[str, Any] | None:
    """The owner may already have written the task. Never repeat a malformed reply."""
    try:
        data = response.json()
        if isinstance(data, dict):
            json.dumps(data, ensure_ascii=False, allow_nan=False).encode("utf-8")
            return data
    except (ValueError, RecursionError):
        pass
    return None


def _conflict_task_ref(response: httpx.Response, body: dict[str, Any]) -> str | None:
    data = _task_reply(response)
    detail = data.get("detail") if data else None
    if not isinstance(detail, dict) or detail.get("code") != "anomaly_already_has_task":
        return None
    if any(detail.get(name) != body[name] for name in ("anomaly_ref", "field_id", "season_id")):
        return None
    return _normalize_task_ref(detail.get("task_ref"))


@dataclass(frozen=True)
class TaskBridgeResult:
    task_ref: str
    persisted: bool
    raw: dict[str, Any]


class GroundVerificationBridge:
    def __init__(self, base_url: str | None = None, timeout: float = 10.0) -> None:
        self._base_url = base_url
        self.timeout = timeout

    @property
    def base_url(self) -> str:
        # Read at call time: the compose default names field-management-service.
        return (self._base_url or os.getenv("TASK_SERVICE_URL", "")).rstrip("/")

    def _headers(
        self, tenant_id: str, idempotency_key: str | None = None, *, method: str = "POST"
    ) -> dict[str, str]:
        token = os.getenv("SAHOOL_AGENT_TOKEN", "")
        key = os.getenv("FIELD_SERVICE_TENANT_ASSERTION_KEY", "")
        if not token:
            raise RuntimeError("task_service_token_not_configured")
        if not key:
            raise RuntimeError("task_service_tenant_assertion_unavailable")
        request_id = str(uuid.uuid4())
        try:
            assertion = create_tenant_assertion(
                key,
                CALLER,
                str(tenant_id),
                key_id=os.getenv("FIELD_SERVICE_TENANT_ASSERTION_KEY_ID", "current"),
                method=method,
                path=SCOUTING_TASKS_PATH,
                request_id=request_id,
            )
        except TenantAssertionError:
            assertion = None
        if not assertion:
            raise RuntimeError("task_service_tenant_assertion_unavailable") from None
        headers = {
            "X-Agent-Token": token,
            "X-Service-Name": CALLER,
            "X-Tenant-Id": str(tenant_id),
            "X-Request-Id": request_id,
            "X-Tenant-Assertion": assertion,
            **({"Idempotency-Key": idempotency_key} if idempotency_key else {}),
        }
        # The HTTP transport may quote a refused header in its own debug logs.
        if any(not v.isascii() or not v.isprintable() or v != v.strip() for v in headers.values()):
            raise RuntimeError("task_service_unavailable") from None
        return headers

    async def find_scouting_task(self, *, anomaly: dict[str, Any], tenant_id: str) -> str | None:
        """The task the owner holds for this anomaly, or None once the owner has said it holds none.

        Anything but a readable answer raises: silence is not the absence of a task.
        """
        base_url = self.base_url
        if not base_url:
            raise RuntimeError("task_service_not_configured")
        scope = {name: anomaly[name] for name in ("field_id", "season_id", "anomaly_ref")}
        try:
            async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
                response = await client.get(
                    f"{base_url}{SCOUTING_TASKS_PATH}",
                    params=scope,
                    headers=self._headers(tenant_id, method="GET"),
                )
        except (httpx.HTTPError, UnicodeEncodeError, httpx.InvalidURL):
            response = None
        # Raise outside the handler. Reporters may also walk __context__.
        if response is None:
            raise RuntimeError("task_service_unavailable") from None
        if response.status_code != 200:
            raise RuntimeError(f"task_service_rejected:{response.status_code}")
        data = _task_reply(response)
        items = data.get("items") if data else None
        if items == []:
            return None
        if isinstance(items, list) and len(items) == 1 and isinstance(items[0], dict):
            task = items[0]
            ref = _normalize_task_ref(task.get("task_ref"))
            if ref and all(task.get(name) == value for name, value in scope.items()):
                return ref
        raise RuntimeError("task_service_status_unreadable") from None

    async def create_scouting_task(
        self,
        *,
        anomaly: dict[str, Any],
        tenant_id: str,
        idempotency_key: str,
    ) -> TaskBridgeResult:
        base_url = self.base_url
        if not base_url:
            raise RuntimeError("task_service_not_configured")
        if not tenant_id or str(anomaly.get("tenant_id") or tenant_id) != str(tenant_id):
            raise RuntimeError("task_service_tenant_mismatch")
        headers = self._headers(tenant_id, idempotency_key)
        body = {
            "anomaly_ref": anomaly["anomaly_ref"],
            "field_id": anomaly["field_id"],
            "season_id": anomaly["season_id"],
            "geometry_ref": anomaly.get("geometry_ref"),
            "priority": anomaly.get("severity", "medium"),
            "verification_deadline": anomaly.get("verification_deadline"),
            "reason_codes": anomaly.get("reason_codes") or [],
        }
        try:
            async with httpx.AsyncClient(timeout=self.timeout, trust_env=False) as client:
                response = await client.post(
                    f"{base_url}{SCOUTING_TASKS_PATH}", json=body, headers=headers
                )
        except (httpx.HTTPError, UnicodeEncodeError, httpx.InvalidURL):
            response = None
        # Raise outside the handler. Reporters may also walk __context__.
        if response is None:
            raise RuntimeError("task_service_unavailable") from None
        if response.status_code == 409:
            existing = _conflict_task_ref(response, body)
            if existing:
                raise TaskAlreadyExists(existing)
        if response.status_code not in {200, 201, 202}:
            raise RuntimeError(f"task_service_rejected:{response.status_code}")
        data = _task_reply(response)
        if data is None or data.get("persisted") is not True:
            raise RuntimeError("task_service_persistence_unconfirmed")
        task_ref = _normalize_task_ref(data.get("task_ref") or data.get("task_id"))
        if task_ref is None:
            raise RuntimeError("task_service_missing_task_ref")
        return TaskBridgeResult(task_ref=task_ref, persisted=True, raw=data)
