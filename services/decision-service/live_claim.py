"""Recheck persisted actors before a new effect. Neither adapter nor browser supplies roles."""

import asyncio
import hmac
import json
import os
from urllib.parse import quote

import httpx

from shared import automatic_irrigation_run
from shared.security import claim_check
from shared.security.specialty_authority import AuthorityRefused, specialty_for_decision
from shared.security.tenant_assertion_headers import tenant_assertion_headers

_ACTORS = """
SELECT a.authorized_by, r.reviewed_by
FROM decision_dispatch_authorizations a
JOIN decision_execution_plans p USING (tenant_id, execution_plan_id, decision_id, review_id,
                                       candidate_lineage_id)
JOIN decision_reviews r USING (tenant_id, decision_id, review_id, candidate_lineage_id)
JOIN decision_record d USING (tenant_id, decision_id, candidate_lineage_id)
WHERE a.tenant_id=$1::uuid AND a.dispatch_authorization_id=$2 AND a.execution_plan_id=$3
  AND a.decision_id=$4 AND a.status='authorized' AND p.status='planned'
  AND r.new_state='approved' AND d.review_state='approved'
  AND p.decision_value_digest IS NOT DISTINCT FROM r.approved_decision_value_digest
  AND p.decision_value_digest IS NOT DISTINCT FROM d.decision_value_digest
"""


# The run is locked by the claim transaction. Only its accepted first delivery
# identifies the human whose execution grant must still cover this valve.
_RUN_STARTER = """
SELECT u.started_by
  FROM decision_automatic_irrigation_runs u
  JOIN decision_execution_requests first_open
    ON first_open.tenant_id=u.tenant_id
   AND first_open.dispatch_authorization_id=u.dispatch_authorization_id
   AND first_open.execution_plan_id=u.execution_plan_id AND first_open.decision_id=u.decision_id
   AND first_open.target_type='equipment' AND first_open.target_id=u.actuator_device_id
   AND first_open.run_opening=1 AND first_open.requested_by=u.started_by
  JOIN decision_execution_delivery_attempts delivered
    ON delivered.tenant_id=first_open.tenant_id
   AND delivered.execution_request_id=first_open.execution_request_id
   AND delivered.receipt_id=first_open.receipt_id
 WHERE u.tenant_id=$1::uuid AND u.dispatch_authorization_id=$2
   AND u.execution_plan_id=$3 AND u.decision_id=$4 AND u.actuator_device_id=$5
   AND u.field_id=$6 AND u.opening_count >= $7 AND u.ended_at IS NULL
   AND first_open.status='accepted' AND delivered.receipt_status='accepted'
"""


async def _execution_subject(conn, request, field):
    requester = request["requested_by"]
    number = request.get("run_opening")
    if number is None or number == 1:
        return requester if requester != "system-scheduler" else None
    if (
        type(number) is not int
        or number < 2
        or request["target_type"] != "equipment"
        or request["operation_type"] != automatic_irrigation_run.OPERATION
    ):
        return None
    starter = await conn.fetchval(
        _RUN_STARTER,
        str(request["tenant_id"]),
        request["dispatch_authorization_id"],
        request["execution_plan_id"],
        request["decision_id"],
        request["target_id"],
        field,
        number,
    )
    if (
        not starter
        or starter == "system-scheduler"
        or requester not in (starter, "system-scheduler")
    ):
        return None
    return starter


async def _query(url, tenant, field, payload):
    context = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    headers = tenant_assertion_headers(
        key=claim_check.key(),
        key_id="current",
        service=claim_check.SERVICE,
        tenant_id=tenant,
        method="GET",
        path=claim_check.path_for(field, context),
    )
    headers[claim_check.HEADER] = context
    headers["Cache-Control"] = "no-store"
    async with httpx.AsyncClient(timeout=2, trust_env=False, follow_redirects=False) as client:
        result = await client.get(
            f"{url.rstrip('/')}/internal/fields/{quote(field, safe='')}/state",
            params={"tenant_id": tenant},
            headers=headers,
        )
        result.raise_for_status()
        body = result.json()
        allowed = body["allowed"]
        if type(allowed) is not bool or not hmac.compare_digest(
            body["proof"], claim_check.proof(headers["X-Tenant-Assertion"], allowed)
        ):
            raise ValueError("invalid claim response")
        return allowed


async def verify_task(tenant, source, payload):
    """Check the reviewed resource and weather against the platform owner, without a cached grant."""
    value = source["decision_value"]
    task = value.get("task_source")
    if (
        not isinstance(task, dict)
        or source.get("decision_type") != "irrigation"
        or not source.get("field_id")
        or not task.get("season_id")
        or task["season_id"] != (source.get("season_id") or value.get("season_id"))
    ):
        return "task_source_mismatch"
    url = os.getenv("DECISION_CLAIM_PLATFORM_URL", "").strip()
    if not url:
        return "claim_authority_unavailable"
    payload["task_snapshot"] = {
        "task_source": task,
        "dispatch_evidence": value.get("dispatch_evidence"),
    }
    try:
        allowed = await asyncio.wait_for(_query(url, tenant, source["field_id"], payload), 3)
    except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError):
        return "claim_authority_unavailable"
    return None if allowed else "task_evidence_or_authority_changed"


async def refusal(conn, request, source, *, production):
    url = os.getenv("DECISION_CLAIM_PLATFORM_URL", "").strip()
    required = (
        production
        or os.getenv("DECISION_CLAIM_AUTHORITY_KEY")
        or any(
            os.getenv(flag, "").lower().strip() in {"1", "true", "on", "yes"}
            for flag in ("SAHOOL_SPECIALTY_ENFORCE", "SAHOOL_FARM_SCOPE_ENFORCE")
        )
    )
    value = source.get("decision_value")
    bound = isinstance(value, dict) and "task_source" in value
    if not url and not required and not bound:
        return None
    if not url:
        return "claim_authority_unavailable"
    tenant = str(request["tenant_id"])
    actors = await conn.fetchrow(
        _ACTORS,
        tenant,
        request["dispatch_authorization_id"],
        request["execution_plan_id"],
        request["decision_id"],
    )
    if not actors or not source.get("field_id"):
        return "claim_authority_denied"
    subject = await _execution_subject(conn, request, source["field_id"])
    if not subject:
        return "claim_authority_denied"
    try:
        payload = dict(
            actors,
            requested_by=subject,
            request_id=request["execution_request_id"],
            specialty=specialty_for_decision(source["decision_type"], source["decision_value"]),
        )
        if bound:
            if (
                request["target_type"] != "task"
                or not isinstance(value["task_source"], dict)
                or request["target_id"] != value["task_source"].get("target_id")
            ):
                return "task_source_mismatch"
            return await verify_task(tenant, source, payload)
        if (
            production
            and request["target_type"] == "task"
            and isinstance(value, dict)
            and "dispatch_evidence" in value
        ):
            return "task_source_missing"
        allowed = await asyncio.wait_for(_query(url, tenant, source["field_id"], payload), 3)
    except AuthorityRefused:
        return "claim_authority_denied"
    except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError):
        return "claim_authority_unavailable"
    return None if allowed else "claim_authority_denied"
