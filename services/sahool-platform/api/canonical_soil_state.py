"""Strict client for soil-service's governed profile snapshot.

Never synthesizes a profile on errors; absence must propagate as ``None``.
"""

from __future__ import annotations

import os
from typing import Any

import httpx

from shared.contracts.soil.profile import SoilProfileSnapshot, validate_soil_profile_snapshot


async def resolve_canonical_soil_state(*, tenant_id: str, field_id: str) -> dict[str, Any] | None:
    """Read the latest governed soil profile and normalize its schema key.

    soil-service publishes ``contract_version: "soil-profile.v1"`` at the top level;
    ``canonical_field_state``'s schema check only recognizes ``schema_version``/``schema``.
    This adds ``schema_version`` from ``contract_version`` without dropping the original
    field. Never synthesizes a profile — returns ``None`` on any failure or absence.
    """
    base = os.getenv("SOIL_SERVICE_URL", "http://sahool-soil-service:8000").rstrip("/")
    token = (
        os.getenv("INTERNAL_SERVICE_TOKEN")
        or os.getenv("SOIL_SERVICE_TOKEN")
        or os.getenv("SAHOOL_AGENT_TOKEN")
    )
    if not token:
        return None
    headers = {"X-Agent-Token": token, "X-Tenant-Id": tenant_id}
    try:
        async with httpx.AsyncClient(timeout=8.0) as client:
            response = await client.get(
                f"{base}/v1/fields/{field_id}/soil/profile",
                headers=headers,
            )
        if response.status_code == 404:
            return None
        response.raise_for_status()
        payload = response.json()
    except (httpx.HTTPError, ValueError, TypeError):
        return None
    if not isinstance(payload, dict):
        return None
    # The field URL and request header are not proof of the returned snapshot's scope.
    # Refuse an unbound or differently scoped snapshot rather than relabeling it locally.
    if payload.get("tenant_id") != tenant_id or payload.get("field_id") != field_id:
        return None
    contract_version = payload.get("contract_version")
    if not isinstance(contract_version, str) or not contract_version:
        if "schema_version" not in payload and "schema" not in payload:
            return None
    normalized = dict(payload)
    if "schema_version" not in normalized and "schema" not in normalized:
        normalized["schema_version"] = contract_version
    # Translate soil-service's governed quality gate into the shared owner declaration.
    # Do not promote a non-executable profile to healthy: it remains present for diagnosis
    # but cannot silently make ``propose`` eligible.
    gate = normalized.get("quality_gate")
    if not isinstance(gate, dict):
        return None
    executable = gate.get("executable")
    passed = gate.get("passed")
    reasons = gate.get("reasons")
    if (
        not isinstance(executable, bool)
        or not isinstance(passed, bool)
        or not isinstance(reasons, list)
        or not all(isinstance(reason, str) for reason in reasons)
        or (executable and not passed)
    ):
        return None
    if not passed or not executable:
        if normalized.get("quality_status") in (None, "validated", "verified"):
            normalized["quality_status"] = "degraded"
        normalized["operational_eligible"] = False
    elif "quality_status" not in normalized:
        normalized["quality_status"] = "verified"
    declared_limitations = normalized.get("limitations", [])
    if not isinstance(declared_limitations, list) or not all(
        isinstance(reason, str) for reason in declared_limitations
    ):
        return None
    if reasons:
        normalized["limitations"] = list(dict.fromkeys([*declared_limitations, *reasons]))
    # Validate the governed snapshot with the shared owner contract, not a local
    # approximation. The client-level quality and schema aliases are outside it.
    profile = {
        key: value for key, value in payload.items() if key in SoilProfileSnapshot.model_fields
    }
    snapshot, _ = validate_soil_profile_snapshot(profile)
    if snapshot is None:
        return None
    return normalized
