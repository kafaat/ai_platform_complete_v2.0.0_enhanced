"""Persist reviewed scouting drafts with the field owner."""

from __future__ import annotations

import hashlib
import json
import os
from contextlib import asynccontextmanager
from typing import Annotated, Any
from urllib.parse import quote

import httpx
from fastapi import APIRouter, Depends, Header, HTTPException, Path, Request, Response
from fm_gateway import (
    INSPECTION_REVIEW,
    OBSERVATION_RECORD,
    Caller,
    caller_connection,
    caller_dependency,
    canonical_role,
    require,
)
from fm_verification_client import VegetationVerificationClient, VerificationRemoteError
from fm_verification_contracts import digest as verification_digest
from fm_verification_store import require_actor as _legacy_actor
from pydantic import BaseModel, ConfigDict, Field, StrictInt, ValidationError

from shared.contracts.remote_sensing.scouting_draft import (
    DRAFT_ANOMALY_REF,
    DRAFT_APPROVAL_CLAIM_PATH,
    DRAFT_APPROVAL_ID,
    DRAFT_APPROVAL_REQUEST_PATH,
    DRAFT_FIELD_ID,
    DRAFT_REVIEWER_CHECK_PATH,
    Digest,
    DraftApprovalClaim,
    DraftApprovalGrant,
    DraftApprovalIntake,
    DraftApprovalRequest,
    DraftReviewerCheck,
    DraftScope,
    SignedDraftApproval,
    assert_drafts_enabled,
    draft_digest,
    draft_service_origin,
    field_owner_headers,
    verified_draft_bearer,
    verify_draft_grant,
    verify_draft_service,
)

router = APIRouter(prefix="/internal/field-tasks/scouting-drafts")
reviewer_router = APIRouter()
_APPROVAL_STATUSES = ("pending", "approved", "denied", "resumed")
_RECEIPT_COLUMNS = (
    "draft_id, tenant_id, approval_id, field_id, season_id, anomaly_ref, anomaly_version, "
    "snapshot_digest, geometry_version, requested_by, reviewed_by, input_hash, grant_digest, created_at"
)


class ScoutingDraftRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")

    field_id: str = Field(pattern=DRAFT_FIELD_ID)
    anomaly_ref: str = Field(pattern=DRAFT_ANOMALY_REF)
    anomaly_version: StrictInt = Field(ge=1)


class PersistScoutingDraft(BaseModel):
    model_config = ConfigDict(extra="forbid")

    input_hash: Digest


def _uses_owner():
    mode = os.getenv("SAHOOL_FIELD_OWNER_WRITES", "0")
    if mode not in ("0", "1"):
        raise HTTPException(503, "scouting_draft_writer_unconfigured")
    return mode == "1"


async def require_actor(conn, caller, field_id, permission):
    if not _uses_owner():
        return await _legacy_actor(conn, caller, field_id, permission)
    require(caller, permission)
    user = await conn.fetchrow("SELECT role, active FROM public.lock_reviewer($1,$2)",
                               caller.tenant_id, caller.user_id)
    if not user or not user["active"] or canonical_role(user["role"]) != caller.role:
        raise HTTPException(403, "verification_reviewer_inactive_or_role_changed")
    field = await conn.fetchrow("SELECT * FROM public.lock_scouting_field($1,$2)",
                                caller.tenant_id, field_id)
    if not field or not field["farm_id"]:
        raise HTTPException(404, "verification_field_farm_unavailable")
    if caller.role != "owner" and not field["granted"]:
        raise HTTPException(403, "verification_farm_grant_required")
    return dict(field)


@asynccontextmanager
async def _draft_connection(caller: Caller):
    import asyncpg

    try:
        if not _uses_owner():
            async with caller_connection(caller) as conn:
                yield conn
            return
        dsn = os.getenv("R29_DATABASE_URL", "")
        if not dsn.startswith(("postgresql://", "postgres://")):
            raise HTTPException(503, "scouting_draft_writer_unconfigured")
        try:
            conn = await asyncpg.connect(dsn, statement_cache_size=0, timeout=8, command_timeout=15)
        except Exception:
            raise HTTPException(503, "scouting_draft_storage_unavailable") from None
        try:
            async with conn.transaction():
                await conn.execute("SET LOCAL search_path=pg_catalog,pg_temp")
                if not await conn.fetchval("""
                    SELECT current_user=session_user AND current_user='sahool_r29_field'
                      AND (SELECT count(*)=1 AND bool_and(roleid='sahool_r27_call_field'::regrole AND NOT admin_option)
                           FROM pg_auth_members WHERE member=session_user::regrole)
                      AND (SELECT count(*)=2 AND bool_and(NOT (rolsuper OR rolcreaterole OR rolcreatedb OR rolbypassrls OR rolreplication))
                           FROM pg_roles WHERE pg_has_role(current_user,oid,'MEMBER'))
                      AND (SELECT count(*)=2 AND bool_and(relrowsecurity AND relforcerowsecurity
                           AND NOT has_table_privilege(oid,'INSERT,UPDATE,DELETE,TRUNCATE')
                           AND NOT has_any_column_privilege(oid,'INSERT,UPDATE'))
                           FROM pg_class WHERE relnamespace='public'::regnamespace
                           AND relname IN ('scouting_task_drafts','scouting_draft_replay_receipts'))
                      AND (SELECT count(*)=4 AND bool_and(prosecdef AND has_function_privilege(oid,'EXECUTE'))
                           FROM pg_proc WHERE pronamespace='public'::regnamespace
                           AND proowner='sahool_r32_owner_scouting'::regrole)
                """):
                    raise HTTPException(503, "scouting_draft_writer_unavailable")
                await conn.execute(
                    "SELECT set_config('app.current_tenant',$1,true), "
                    "set_config('app.current_user_id',$2,true), set_config('app.current_role',$3,true)",
                    caller.tenant_id, caller.user_id, caller.role,
                )
                yield conn
        finally:
            await conn.close(timeout=4)
    except (asyncpg.PostgresError, asyncpg.InterfaceError, OSError) as exc:
        raise HTTPException(503, "scouting_draft_storage_unavailable") from exc


def _approval_id(
    caller: Caller, idempotency_key: str, legacy_scope: DraftScope | None = None
) -> str:
    key_scope = ["scouting-draft:approval-id:v3", caller.tenant_id, caller.user_id, idempotency_key]
    if legacy_scope is not None:
        # The old id can be recovered only for the same owner-verified scope.
        key_scope[0] = "scouting-draft:approval-id:v2"
        key_scope.append(draft_digest(legacy_scope))
    encoded = json.dumps(key_scope, separators=(",", ":"))
    return "apr_" + hashlib.sha256(encoded.encode()).hexdigest()[:32]


async def _platform_active_season(field_id: str, bearer: str) -> str:
    if field_id in {".", ".."}:
        raise HTTPException(422, "scouting_draft_invalid_field_id")
    platform = draft_service_origin(os.getenv("SCOUTING_DRAFT_PLATFORM_URL", ""))
    try:
        async with httpx.AsyncClient(
            timeout=5.0, trust_env=False, follow_redirects=False
        ) as client:
            response = await client.get(
                f"{platform}/api/v1/fields/{quote(field_id, safe='')}/seasons",
                headers={"Authorization": bearer},
            )
        if response.status_code in {401, 403, 404}:
            raise HTTPException(response.status_code, "scouting_draft_season_access_refused")
        response.raise_for_status()
        seasons = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, "scouting_draft_seasons_unavailable") from exc

    if not isinstance(seasons, list) or any(
        not isinstance(season, dict)
        or season.get("field_id") != field_id
        or not isinstance(season.get("status"), str)
        or not isinstance(season.get("season_id"), str)
        or not season["season_id"]
        for season in seasons
    ):
        raise HTTPException(503, "scouting_draft_season_receipt_invalid")
    active = [season["season_id"] for season in seasons if season["status"] == "active"]
    if len(active) != 1:
        raise HTTPException(409, "scouting_draft_requires_one_active_season")
    return active[0]


async def _current_scope(
    caller: Caller, field_id: str, anomaly_ref: str, bearer: str, permission: str
) -> DraftScope:
    async with _draft_connection(caller) as conn:
        field = await require_actor(conn, caller, field_id, permission)
    season_id = await _platform_active_season(field_id, bearer)
    try:
        context = await VegetationVerificationClient().context(caller.tenant_id, anomaly_ref)
    except VerificationRemoteError as exc:
        if (exc.status, exc.detail) == (404, "anomaly not found"):
            raise HTTPException(404, "scouting_draft_anomaly_not_found") from exc
        raise HTTPException(503, "scouting_draft_anomaly_unavailable") from exc

    record = context.get("anomaly")
    payload = record.get("payload") if isinstance(record, dict) else None
    if (
        context.get("schema_version") != "sahool.verification-context/v1"
        or context.get("persisted") is not True
        or not isinstance(payload, dict)
    ):
        raise HTTPException(503, "scouting_draft_anomaly_receipt_invalid")
    identities = {
        "tenant_id": caller.tenant_id,
        "field_id": field_id,
        "season_id": season_id,
        "anomaly_ref": anomaly_ref,
    }
    if any(
        record.get(name) != expected or payload.get(name) != expected
        for name, expected in identities.items()
    ):
        raise HTTPException(409, "scouting_draft_anomaly_scope_mismatch")
    try:
        scope = DraftScope(
            **identities,
            anomaly_version=record.get("aggregate_version"),
            snapshot_digest=context.get("snapshot_digest"),
            geometry_version=field["geometry_version"],
        )
        observed_digest = verification_digest(record)
    except (TypeError, ValueError) as exc:
        raise HTTPException(503, "scouting_draft_anomaly_receipt_invalid") from exc
    if scope.snapshot_digest != observed_digest:
        raise HTTPException(503, "scouting_draft_anomaly_digest_mismatch")
    if (
        record.get("status") not in ("detected", "triaged")
        or payload.get("status") not in (None, record["status"])
        or record.get("task_ref") is not None
        or payload.get("task_ref") is not None
        or payload.get("verification_reservation") is not None
    ):
        raise HTTPException(409, "scouting_draft_anomaly_not_eligible")
    return scope


def _advisor_refusal(path: str, response: httpx.Response) -> HTTPException:
    if path != DRAFT_APPROVAL_REQUEST_PATH or response.status_code != 409:
        return HTTPException(response.status_code, "scouting_draft_approval_refused")
    try:
        error = response.json()
    except ValueError:
        error = None
    if isinstance(error, dict) and error.get("detail") == "scouting_draft_scope_changed":
        return HTTPException(409, "scouting_draft_scope_changed")
    return HTTPException(409, "idempotency_key_reused_with_different_request")


async def _advisor_post(path: str, tenant_id: str, body: BaseModel) -> dict[str, Any]:
    advisor = draft_service_origin(os.getenv("SCOUTING_DRAFT_ADVISOR_URL", ""))
    headers = field_owner_headers(path, tenant_id, body)
    try:
        async with httpx.AsyncClient(
            timeout=5.0, trust_env=False, follow_redirects=False
        ) as client:
            response = await client.post(
                f"{advisor}{path}", headers=headers, json=body.model_dump(mode="json")
            )
        if response.status_code in {403, 404, 409}:
            raise _advisor_refusal(path, response)
        response.raise_for_status()
        result = response.json()
    except (httpx.HTTPError, ValueError) as exc:
        raise HTTPException(503, "scouting_draft_approval_unavailable") from exc
    if not isinstance(result, dict):
        raise HTTPException(503, "scouting_draft_approval_receipt_invalid")
    return result


async def _lock_draft_request(conn, caller: Caller, approval_id: str) -> None:
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
        f"scouting-draft:{caller.tenant_id}:{approval_id}",
        timeout=5.0,
    )


async def _find_request_receipt(conn, caller: Caller, approval_id: str):
    return await conn.fetchrow(
        "SELECT * FROM public.read_scouting_replay($1,$2,$3)"
        if _uses_owner() else "SELECT input_hash, field_id, anomaly_ref, anomaly_version FROM scouting_draft_replay_receipts "
        "WHERE tenant_id=$1::uuid AND requested_by=$2 AND approval_id=$3",
        caller.tenant_id,
        caller.user_id,
        approval_id,
    )


async def _stored_draft(
    conn,
    caller: Caller,
    approval_id: str,
    body: ScoutingDraftRequest,
    *,
    input_hash: str | None = None,
) -> dict[str, Any] | None:
    receipt = await _find_request_receipt(conn, caller, approval_id)
    if receipt is None:
        return None
    await require_actor(conn, caller, receipt["field_id"], OBSERVATION_RECORD)
    if (receipt["field_id"], receipt["anomaly_ref"], receipt["anomaly_version"]) != (
        body.field_id,
        body.anomaly_ref,
        body.anomaly_version,
    ) or (input_hash is not None and receipt["input_hash"] != input_hash):
        raise HTTPException(409, "idempotency_key_reused_with_different_request")
    return {"approval_id": approval_id, "status": "resumed", "replayed": True}


async def _find_receipt(conn, caller: Caller, approval_id: str):
    return await conn.fetchrow(
        "SELECT * FROM public.read_scouting_receipt($1,$2)"
        if _uses_owner() else f"SELECT {_RECEIPT_COLUMNS} FROM scouting_task_drafts WHERE tenant_id=$1::uuid AND approval_id=$2",
        caller.tenant_id,
        approval_id,
    )


async def _persist_receipt(conn, caller: Caller, grant: DraftApprovalGrant):
    request = grant.request
    scope = request.scope
    grant_hash = draft_digest(grant)
    # Refresh the farm grant immediately before the INSERT. The runtime has read-only grant
    # access. require_actor holds the user and field rows stable through the transaction.
    field = await require_actor(conn, caller, scope.field_id, INSPECTION_REVIEW)
    if field["geometry_version"] != scope.geometry_version:
        raise HTTPException(409, "scouting_draft_scope_changed")
    dedicated = _uses_owner()
    row = await conn.fetchrow(
        "SELECT * FROM public.write_scouting_receipt($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14)"
        if dedicated else f"""
        INSERT INTO scouting_task_drafts (
            tenant_id, approval_id, field_id, season_id, anomaly_ref, anomaly_version,
            snapshot_digest, geometry_version, requested_by, reviewed_by, input_hash,
            grant_digest, decided_at, resumed_at
        ) VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14)
        ON CONFLICT (tenant_id, approval_id) DO NOTHING
        RETURNING {_RECEIPT_COLUMNS}
        """,
        scope.tenant_id,
        request.approval_id,
        scope.field_id,
        scope.season_id,
        scope.anomaly_ref,
        scope.anomaly_version,
        scope.snapshot_digest,
        scope.geometry_version,
        request.requested_by,
        grant.reviewed_by,
        grant.input_hash,
        grant_hash,
        grant.decided_at,
        grant.resumed_at,
    )
    if row is not None:
        if dedicated:
            return row, False
        # Publish the requester's binding in the same reviewer transaction as the receipt.
        await conn.execute(
            """
            INSERT INTO scouting_draft_replay_receipts (
                tenant_id, approval_id, requested_by, input_hash, field_id, anomaly_ref, anomaly_version
            ) VALUES ($1, $2, $3, $4, $5, $6, $7)
            """,
            scope.tenant_id,
            request.approval_id,
            request.requested_by,
            grant.input_hash,
            scope.field_id,
            scope.anomaly_ref,
            scope.anomaly_version,
        )
        return row, False
    winner = await _find_receipt(conn, caller, request.approval_id)
    if winner is None or winner["grant_digest"] != grant_hash:
        raise HTTPException(409, "scouting_draft_owner_receipt_conflict")
    return winner, True


def _receipt(row, response: Response, *, replayed: bool) -> dict[str, Any]:
    response.status_code = 200 if replayed else 201
    scope = DraftScope(
        tenant_id=row["tenant_id"],
        field_id=row["field_id"],
        season_id=row["season_id"],
        anomaly_ref=row["anomaly_ref"],
        anomaly_version=row["anomaly_version"],
        snapshot_digest=row["snapshot_digest"],
        geometry_version=row["geometry_version"],
    )
    return {
        "status": "draft",
        "persisted": True,
        "replayed": replayed,
        "approval_id": row["approval_id"],
        "draft_id": str(row["draft_id"]),
        "scope": scope.model_dump(mode="json"),
        "requested_by": row["requested_by"],
        "reviewed_by": row["reviewed_by"],
        "created_at": row["created_at"].isoformat(),
    }


@reviewer_router.post("/internal/scouting-drafts/reviewer-check", include_in_schema=False)
async def check_scouting_draft_reviewer(
    body: DraftReviewerCheck,
    assertion: str | None = Header(None, alias="X-Scouting-Draft-Assertion"),
    request_id: str | None = Header(None, alias="X-Request-Id"),
) -> dict[str, Any]:
    assert_drafts_enabled()
    tenant_id = str(body.tenant_id)
    verify_draft_service(DRAFT_REVIEWER_CHECK_PATH, tenant_id, body, assertion, request_id)
    caller = Caller(tenant_id, body.reviewer_id, canonical_role(body.role))
    async with _draft_connection(caller) as conn:
        await require_actor(conn, caller, body.field_id, INSPECTION_REVIEW)
    return {
        "eligible": True,
        "tenant_id": tenant_id,
        "field_id": body.field_id,
        "reviewer_id": body.reviewer_id,
    }


@router.post("/requests")
async def request_scouting_draft(
    body: ScoutingDraftRequest,
    request: Request,
    idempotency_key: Annotated[
        str, Header(alias="Idempotency-Key", pattern=r"^[A-Za-z0-9_.:-]{16,128}$")
    ],
    caller: Caller = Depends(caller_dependency(OBSERVATION_RECORD)),
    raw_role: str | None = Header(None, alias="X-User-Role"),
) -> dict[str, Any]:
    assert_drafts_enabled()
    bearer = await verified_draft_bearer(request, caller.tenant_id, caller.user_id, raw_role)
    approval_id = _approval_id(caller, idempotency_key)
    # A stored request needs its original body and today's field permission. Its past
    # season and anomaly were verified before persistence and need no read from their owners.
    async with _draft_connection(caller) as conn:
        await _lock_draft_request(conn, caller, approval_id)
        stored = await _stored_draft(conn, caller, approval_id, body)
        if stored is not None:
            return stored
    scope = await _current_scope(
        caller, body.field_id, body.anomaly_ref, bearer, OBSERVATION_RECORD
    )
    if scope.anomaly_version != body.anomaly_version:
        raise HTTPException(409, "scouting_draft_anomaly_version_changed")
    legacy_id = _approval_id(caller, idempotency_key, scope)
    try:
        approval = DraftApprovalRequest(
            approval_id=approval_id, requested_by=caller.user_id, scope=scope
        )
    except ValidationError as exc:
        raise HTTPException(422, "scouting_draft_invalid_requester") from exc
    async with _draft_connection(caller) as conn:
        # Serialize the receipt lookup and submission with a reviewer finishing persistence.
        for candidate in sorted((approval_id, legacy_id)):
            await _lock_draft_request(conn, caller, candidate)
        stored = await _stored_draft(conn, caller, approval_id, body)
        if stored is not None:
            return stored
        legacy = approval.model_copy(update={"approval_id": legacy_id})
        stored = await _stored_draft(conn, caller, legacy_id, body, input_hash=draft_digest(legacy))
        if stored is not None:
            return stored
        intake = DraftApprovalIntake(request=approval, legacy_approval_id=legacy_id)
        result = await _advisor_post(DRAFT_APPROVAL_REQUEST_PATH, caller.tenant_id, intake)
    if (
        result.get("approval_id") not in (approval_id, legacy_id)
        or result.get("status") not in _APPROVAL_STATUSES
        or not isinstance(result.get("replayed"), bool)
        or (result.get("approval_id") == legacy_id and result["replayed"] is not True)
    ):
        raise HTTPException(503, "scouting_draft_approval_receipt_invalid")
    return {name: result[name] for name in ("approval_id", "status", "replayed")}


@router.post("/{approval_id}/persist", status_code=201)
async def persist_scouting_draft(
    approval_id: Annotated[str, Path(pattern=DRAFT_APPROVAL_ID)],
    body: PersistScoutingDraft,
    request: Request,
    response: Response,
    caller: Caller = Depends(caller_dependency(INSPECTION_REVIEW)),
    raw_role: str | None = Header(None, alias="X-User-Role"),
) -> dict[str, Any]:
    assert_drafts_enabled()
    bearer = await verified_draft_bearer(request, caller.tenant_id, caller.user_id, raw_role)
    try:
        claim = DraftApprovalClaim(
            tenant_id=caller.tenant_id, approval_id=approval_id, reviewer_id=caller.user_id
        )
    except ValidationError as exc:
        raise HTTPException(422, "scouting_draft_invalid_reviewer") from exc
    async with _draft_connection(caller) as conn:
        await _lock_draft_request(conn, caller, approval_id)
        existing = await _find_receipt(conn, caller, approval_id)
        if existing is not None:
            if existing["reviewed_by"] != caller.user_id:
                raise HTTPException(404, "scouting_draft_approval_not_found")
            await require_actor(conn, caller, existing["field_id"], INSPECTION_REVIEW)
            if existing["input_hash"] != body.input_hash:
                raise HTTPException(409, "scouting_draft_input_hash_mismatch")
            return _receipt(existing, response, replayed=True)

        result = await _advisor_post(DRAFT_APPROVAL_CLAIM_PATH, caller.tenant_id, claim)
        try:
            signed = SignedDraftApproval.model_validate(result)
        except ValidationError as exc:
            raise HTTPException(503, "scouting_draft_approval_receipt_invalid") from exc
        grant = verify_draft_grant(signed)
        scope = grant.request.scope
        if (
            grant.request.approval_id != approval_id
            or str(scope.tenant_id) != caller.tenant_id
            or grant.reviewed_by != caller.user_id
        ):
            raise HTTPException(503, "scouting_draft_approval_binding_invalid")
        if grant.input_hash != body.input_hash:
            raise HTTPException(409, "scouting_draft_input_hash_mismatch")
        current_scope = await _current_scope(
            caller, scope.field_id, scope.anomaly_ref, bearer, INSPECTION_REVIEW
        )
        if current_scope != scope:
            raise HTTPException(409, "scouting_draft_scope_changed")
        row, replayed = await _persist_receipt(conn, caller, grant)
        return _receipt(row, response, replayed=replayed)
