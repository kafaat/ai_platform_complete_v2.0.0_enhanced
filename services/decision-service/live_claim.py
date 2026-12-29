"""Recheck persisted actors before a new effect. Neither adapter nor browser supplies roles."""

import asyncio
import hmac
import json
import os
from urllib.parse import quote

import httpx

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


async def _query(url, tenant, field, payload):
    context = json.dumps(payload, sort_keys=True, separators=(",", ":"))
    headers = tenant_assertion_headers(
        key=claim_check.key(), key_id="current", service=claim_check.SERVICE,
        tenant_id=tenant, method="GET", path=claim_check.path_for(field, context),
    )
    headers[claim_check.HEADER] = context
    headers["Cache-Control"] = "no-store"
    async with httpx.AsyncClient(timeout=2, trust_env=False, follow_redirects=False) as client:
        result = await client.get(
            f"{url.rstrip('/')}/internal/fields/{quote(field, safe='')}/state",
            params={"tenant_id": tenant}, headers=headers,
        )
        result.raise_for_status()
        body = result.json()
        allowed = body["allowed"]
        if type(allowed) is not bool or not hmac.compare_digest(
            body["proof"], claim_check.proof(headers["X-Tenant-Assertion"], allowed)
        ):
            raise ValueError("invalid claim response")
        return allowed


async def refusal(conn, request, source, *, production):
    url = os.getenv("DECISION_CLAIM_PLATFORM_URL", "").strip()
    required = production or os.getenv("DECISION_CLAIM_AUTHORITY_KEY") or any(
        os.getenv(flag, "").lower().strip() in {"1", "true", "on", "yes"}
        for flag in ("SAHOOL_SPECIALTY_ENFORCE", "SAHOOL_FARM_SCOPE_ENFORCE")
    )
    if not url and not required:
        return None
    if not url:
        return "claim_authority_unavailable"
    tenant = str(request["tenant_id"])
    actors = await conn.fetchrow(
        _ACTORS, tenant, request["dispatch_authorization_id"], request["execution_plan_id"],
        request["decision_id"],
    )
    if not actors or not source.get("field_id"):
        return "claim_authority_denied"
    try:
        payload = dict(
            actors, requested_by=request["requested_by"], request_id=request["execution_request_id"],
            specialty=specialty_for_decision(source["decision_type"], source["decision_value"]),
        )
        allowed = await asyncio.wait_for(_query(url, tenant, source["field_id"], payload), 3)
    except AuthorityRefused:
        return "claim_authority_denied"
    except (httpx.HTTPError, TimeoutError, ValueError, TypeError, KeyError):
        return "claim_authority_unavailable"
    return None if allowed else "claim_authority_denied"
