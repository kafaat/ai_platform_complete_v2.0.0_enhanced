"""Call the tenant-bound Agriai Phase 10 commands inside the caller's transaction."""

from __future__ import annotations

import json

from fastapi import HTTPException

from api.owner_commands import platform_caller

# Only persisted fields are sent, in particular never the dataset's record array.
_FIELDS = {
    "spec": "feature_set_id name version entity_type feature_names label_names freshness_hours quality_gates",
    "dataset": "dataset_id feature_set_id entity_type entity_count row_count status quality object_uri",
    "decision": "decision_id task champion_model_id challenger_model_id decision reasons metric_deltas rollout",
    "scenario": "scenario_id field_id crop assumptions baseline projected deltas risk_flags",
    "feature_set": "feature_set_id name version entity_type feature_ids feature_names registry_version",
    "model": "model_id model_name version task framework artifact_uri artifact_hash dataset_version_id feature_set_id metrics status",
}


async def record_learning(conn, tenant, kind, record):
    fields = _FIELDS[kind].split()
    if record.get("tenant_id") is not None and str(record["tenant_id"]) != str(tenant):
        raise HTTPException(409, "learning_tenant_mismatch")
    payload = {k: record[k] for k in fields if record.get(k) is not None}
    key = payload.get(fields[0])
    if not isinstance(key, str) or not key.strip():
        raise HTTPException(422, "learning_identity_required")
    try:
        async with platform_caller(conn, tenant):
            receipt = await conn.fetchval(
                "SELECT public.agriai_record_learning($1::uuid,$2::text,$3::jsonb)",
                tenant,
                kind,
                json.dumps(payload, default=str, allow_nan=False),
            )
    except Exception as exc:
        if getattr(exc, "sqlstate", None) == "23505":
            raise HTTPException(409, "learning_identity_conflict") from exc
        raise
    if receipt != key:
        raise HTTPException(503, "learning_owner_receipt_missing")
