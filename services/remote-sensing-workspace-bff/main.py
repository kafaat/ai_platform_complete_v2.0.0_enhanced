"""RS-9 single aggregation point for the remote-sensing field workspace."""

from __future__ import annotations

import asyncio
import os

# Identifiers travel into internal upstream URLs; constrain them so an encoded
# "?"/"#"/"/" can never rewrite the upstream path or query.
import re
import uuid
from typing import Any

import httpx
from fastapi import FastAPI, Header, HTTPException, Query

from shared.security.decision_service_auth import (
    DecisionServiceAuthUnavailable,
    decision_service_auth_headers,
)
from shared.security.service_tenant_assertion import (
    TenantAssertionError,
    create_tenant_assertion,
)

_ID_RE = re.compile(r"^[A-Za-z0-9_.:-]{1,128}$")

app = FastAPI(title="SAHOOL Remote Sensing Workspace BFF", version="1.0.0")

INDICATORS_URL = os.getenv(
    "INDICATORS_SERVICE_URL", "http://sahool-indicators-service:8000"
).rstrip("/")
VEGETATION_URL = os.getenv(
    "VEGETATION_SERVICE_URL", "http://sahool-vegetation-analysis:8000"
).rstrip("/")
DECISION_URL = os.getenv("DECISION_SERVICE_URL", "http://sahool-decision-service:8160").rstrip("/")
PLATFORM_URL = os.getenv("PLATFORM_API_URL", "http://sahool-platform:8000").rstrip("/")
TASK_URL = os.getenv("TASK_SERVICE_URL", "").rstrip("/")
# W1-20: the owner of field tasks (field-management-service) serves the anomaly scouting tasks
# service-to-service, like its /internal/fields reads: shared service token, this caller's name,
# the platform-verified tenant and a tenant assertion bound to method, path and request id.
SCOUTING_TASKS_PATH = "/internal/field-tasks/scouting"
TASK_CALLER = "remote-sensing-workspace-bff"
TIMEOUT = float(os.getenv("WORKSPACE_BFF_TIMEOUT_S", "6"))
_ALLOWED = {"overview", "timeline", "anomalies", "ground", "decisions", "compare", "outcomes"}


@app.get("/healthz")
def healthz() -> dict[str, str]:
    return {"status": "ok", "service": "remote-sensing-workspace-bff"}


@app.get("/readyz")
def readyz() -> dict[str, Any]:
    required = {
        "indicators": INDICATORS_URL,
        "vegetation": VEGETATION_URL,
        "decision": DECISION_URL,
        "platform": PLATFORM_URL,
    }
    missing = sorted(name for name, value in required.items() if not value)
    try:
        decision_service_auth_headers()
    except DecisionServiceAuthUnavailable:
        missing.append("decision_auth")
    if missing:
        raise HTTPException(
            503, detail={"code": "workspace_upstream_not_configured", "services": missing}
        )
    return {
        "status": "ready",
        "service": "remote-sensing-workspace-bff",
        "task_service_configured": bool(TASK_URL),
    }


async def _get(
    client: httpx.AsyncClient,
    url: str,
    headers: dict[str, str],
    params: dict[str, Any] | None = None,
) -> dict[str, Any]:
    response = await client.get(url, headers=headers, params=params)
    if response.status_code >= 400:
        raise RuntimeError(f"upstream_{response.status_code}")
    return response.json()


class TaskServiceAuthUnavailable(RuntimeError):
    pass


def _task_service_headers(tenant: str) -> dict[str, str]:
    """Service credentials for the scouting-task read; the user's bearer is never forwarded."""
    token = os.getenv("SAHOOL_AGENT_TOKEN", "")
    key = os.getenv("FIELD_SERVICE_TENANT_ASSERTION_KEY", "")
    if not token or not key:
        raise TaskServiceAuthUnavailable("task_service_auth_not_configured")
    request_id = str(uuid.uuid4())
    try:
        assertion = create_tenant_assertion(
            key,
            TASK_CALLER,
            tenant,
            key_id=os.getenv("FIELD_SERVICE_TENANT_ASSERTION_KEY_ID", "current"),
            method="GET",
            path=SCOUTING_TASKS_PATH,
            request_id=request_id,
        )
    except TenantAssertionError as exc:
        raise TaskServiceAuthUnavailable("task_service_auth_not_configured") from exc
    return {
        "X-Agent-Token": token,
        "X-Service-Name": TASK_CALLER,
        "X-Tenant-Id": tenant,
        "X-Request-Id": request_id,
        "X-Tenant-Assertion": assertion,
    }


async def _require_visible_field(
    client: httpx.AsyncClient, authorization: str, field_id: str
) -> None:
    """Ask the platform whether this user may see the field (ADR-0053, farm scope).

    The decision and task services answer this service for the whole tenant, so it is asked before
    any of them. The platform's own field read is the answer: 200 with that very field, or 404 for
    a field on a farm the user was not given and for one that does not exist. Anything else is no
    answer, and nothing is shown.
    """
    try:
        response = await client.get(
            f"{PLATFORM_URL}/api/v1/fields/{field_id}", headers={"Authorization": authorization}
        )
        if response.status_code == 404:
            raise HTTPException(404, detail="workspace_field_not_found")
        if response.status_code in {401, 403}:
            raise HTTPException(response.status_code, detail="workspace_access_denied")
        response.raise_for_status()
        if response.json()["field_id"] != field_id:
            raise ValueError("answered for another field")
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(503, detail="workspace_field_scope_unavailable") from exc


async def _workspace_identity(
    client: httpx.AsyncClient, authorization: str, requested_tenant: str, field_id: str
) -> str:
    """Ask the existing session/RBAC owner before using internal service authority.

    Never mint a trusted tenant header from the caller's X-Tenant-Id. The
    permission list is computed by the platform's canonical has_permission. When the platform
    says the user's farms limit what they may see, the field is asked too.
    """
    try:
        response = await client.get(
            f"{PLATFORM_URL}/api/v1/auth/me", headers={"Authorization": authorization}
        )
        if response.status_code in {401, 403}:
            raise HTTPException(response.status_code, detail="workspace_access_denied")
        response.raise_for_status()
        user = response.json()["user"]
        tenant = user["tenant_id"]
        permissions = user["permissions"]
        farm_scoped = user.get("farm_scope_enforced")
        if not isinstance(tenant, str) or not _ID_RE.fullmatch(tenant):
            raise ValueError("invalid trusted tenant")
        if not isinstance(permissions, list) or not all(isinstance(p, str) for p in permissions):
            raise ValueError("invalid permission projection")
    except (httpx.HTTPError, ValueError, KeyError, TypeError) as exc:
        raise HTTPException(503, detail="workspace_identity_unavailable") from exc
    if tenant != requested_tenant or "recommendation:view" not in permissions:
        raise HTTPException(403, detail="workspace_access_denied")
    if farm_scoped:
        await _require_visible_field(client, authorization, field_id)
    return tenant


_RECON_UNAVAILABLE_STATUSES = {"unavailable", "stub", "disabled", "error", "not_configured"}


def _verified_outcome_count(outcomes: Any) -> int | None:
    """Verified-outcome count only when the upstream states one explicitly.

    Accepts an integer ``verified_outcome_count`` or a ``verified_outcomes`` list,
    either at the top level or inside ``outcome_reconciliation``. Anything else
    (absent, stub summary, wrong type) is ``None`` — an unknown, not a zero.
    """
    if not isinstance(outcomes, dict):
        return None
    recon = outcomes.get("outcome_reconciliation")
    for scope in (recon if isinstance(recon, dict) else {}, outcomes):
        count = scope.get("verified_outcome_count")
        if isinstance(count, int) and not isinstance(count, bool) and count >= 0:
            return count
        items = scope.get("verified_outcomes")
        if isinstance(items, list):
            return len(items)
    return None


def _outcome_reconciliation_status(outcomes: Any) -> tuple[str | None, bool | None]:
    """Return ``(status, available)`` from an explicit upstream status only.

    The decision service labels its summary with ``status`` or ``source``
    (``store`` / ``unavailable``). No explicit label ⇒ ``(None, None)``: a
    non-empty dict of zeros is not evidence that reconciliation is available.
    """
    if not isinstance(outcomes, dict):
        return None, None
    recon = outcomes.get("outcome_reconciliation")
    if not isinstance(recon, dict):
        return None, None
    status = recon.get("status") or recon.get("source")
    if not isinstance(status, str) or not status.strip():
        return None, None
    status = status.strip()
    return status, status.lower() not in _RECON_UNAVAILABLE_STATUSES


@app.get("/v1/fields/{field_id}/remote-sensing-workspace")
async def workspace(
    field_id: str,
    season_id: str,
    include: str = Query(default="overview,timeline,anomalies,ground,decisions,compare,outcomes"),
    authorization: str = Header(..., alias="Authorization"),
    tenant_id: str = Header(..., alias="X-Tenant-Id"),
    ground_cursor: str | None = Query(None, min_length=1, max_length=128),
) -> dict[str, Any]:
    sections = {part.strip() for part in include.split(",") if part.strip()}
    unknown = sorted(sections - _ALLOWED)
    if unknown:
        raise HTTPException(422, detail={"code": "unknown_workspace_sections", "sections": unknown})
    if not authorization.strip() or len(authorization) > 8192:
        raise HTTPException(400, detail={"code": "invalid_authorization"})
    if not _ID_RE.fullmatch(tenant_id):
        raise HTTPException(400, detail={"code": "invalid_tenant_id"})
    if not _ID_RE.fullmatch(field_id):
        raise HTTPException(400, detail={"code": "invalid_field_id"})
    if not _ID_RE.fullmatch(season_id):
        raise HTTPException(400, detail={"code": "invalid_season_id"})
    result: dict[str, Any] = {
        "field_id": field_id,
        "season_id": season_id,
        "sections": {},
        "partial": False,
    }

    # Internal service DNS must not be redirected through ambient HTTP/SOCKS
    # proxy variables. This also keeps tenant-scoped upstream traffic inside
    # the SAHOOL network boundary.
    async with httpx.AsyncClient(timeout=TIMEOUT, trust_env=False) as client:
        tenant = await _workspace_identity(client, authorization, tenant_id, field_id)
        headers = {"Authorization": authorization, "X-Tenant-Id": tenant}
        decision_headers: dict[str, str] = {}
        if sections & {"decisions", "outcomes", "overview"}:
            try:
                decision_headers = {**decision_service_auth_headers(), "X-Tenant-Id": tenant}
            except DecisionServiceAuthUnavailable as exc:
                raise HTTPException(503, detail=str(exc)) from exc
        calls: dict[str, Any] = {}
        if "timeline" in sections or "overview" in sections or "compare" in sections:
            calls["timeline"] = _get(
                client,
                f"{INDICATORS_URL}/v1/fields/{field_id}/observation-timeline",
                headers,
                {"season_id": season_id},
            )
        if "anomalies" in sections or "overview" in sections or "ground" in sections:
            calls["anomalies"] = _get(
                client,
                f"{VEGETATION_URL}/v1/fields/{field_id}/signal-anomalies",
                headers,
                {"season_id": season_id},
            )
        if "decisions" in sections or "overview" in sections:
            calls["decisions"] = _get(
                client,
                f"{DECISION_URL}/v1/decisions",
                decision_headers,
                {"field_id": field_id, "season_id": season_id, "limit": 100},
            )
        if "outcomes" in sections or "overview" in sections:
            calls["outcomes"] = _get(
                client,
                f"{DECISION_URL}/v1/outcomes/reconciled",
                decision_headers,
                {"field_id": field_id, "season_id": season_id},
            )
        task_auth_error = ""
        if "ground" in sections and TASK_URL:
            try:
                task_headers = _task_service_headers(tenant)
            except TaskServiceAuthUnavailable as exc:
                task_auth_error = str(exc)
            else:
                calls["ground"] = _get(
                    client,
                    f"{TASK_URL}{SCOUTING_TASKS_PATH}",
                    task_headers,
                    {
                        "field_id": field_id,
                        "season_id": season_id,
                        **({"cursor": ground_cursor} if ground_cursor else {}),
                    },
                )

        names = list(calls)
        values = await asyncio.gather(*(calls[name] for name in names), return_exceptions=True)
        raw: dict[str, Any] = {}
        errors: dict[str, str] = {}
        for name, value in zip(names, values, strict=True):
            if isinstance(value, Exception):
                message = str(value)
                if name == "ground" and ground_cursor is not None and message == "upstream_400":
                    raise HTTPException(400, detail={"code": "invalid_ground_page_request"})
                errors[name] = (
                    message if message.startswith("upstream_") else "upstream_unavailable"
                )
            else:
                raw[name] = value

    if "timeline" in sections:
        result["sections"]["timeline"] = raw.get("timeline", {"entries": []})
    if "anomalies" in sections:
        result["sections"]["anomalies"] = raw.get("anomalies", {"anomalies": []})
    if "decisions" in sections:
        result["sections"]["decisions"] = raw.get("decisions", {"decisions": [], "count": 0})
    if "outcomes" in sections:
        result["sections"]["outcomes"] = raw.get("outcomes", {"outcome_reconciliation": {}})
    if "ground" in sections:
        if TASK_URL and not task_auth_error:
            result["sections"]["ground"] = raw.get("ground", {"items": []})
        else:
            result["sections"]["ground"] = {
                "configured": False,
                "items": [],
                "reason": task_auth_error or "task_service_not_configured",
            }
    if "compare" in sections:
        timeline = raw.get("timeline", {})
        result["sections"]["compare"] = {
            "latest_observation_refs": timeline.get("latest_observation_refs", {}),
            "items": timeline.get("entries", [])[:2],
        }
    if "overview" in sections:
        timeline = raw.get("timeline", {})

        def listed(source: str, key: str) -> list | None:
            """The source's list, or None: a source that did not answer has no count of 0."""
            rows = (raw.get(source) or {}).get(key)
            return rows if isinstance(rows, list) else None

        entries = listed("timeline", "entries")
        anomalies = listed("anomalies", "anomalies")
        decisions = listed("decisions", "decisions")

        outcomes_payload = raw.get("outcomes")
        recon_status, recon_available = _outcome_reconciliation_status(outcomes_payload)

        result["sections"]["overview"] = {
            "latest_observation_refs": timeline.get("latest_observation_refs", {}),
            "observation_count": None if entries is None else len(entries),
            "open_anomaly_count": None
            if anomalies is None
            else sum(1 for item in anomalies if item.get("status") != "resolved"),
            # field-wide today: upstream /v1/decisions has no season filter yet;
            # season_id is forwarded for forward-compatibility. decision_scope says so.
            "decision_count": None if decisions is None else len(decisions),
            "decision_scope": "field",
            # null when the upstream carries no explicit verified count/list — never a 0
            "verified_outcome_count": _verified_outcome_count(outcomes_payload),
            "outcome_reconciliation_status": recon_status,
            "outcome_reconciliation_available": recon_available,
        }
    if errors:
        result["partial"] = True
        result["errors"] = errors
    return result
