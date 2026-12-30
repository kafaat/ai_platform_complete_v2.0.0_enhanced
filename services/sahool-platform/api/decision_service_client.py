"""Thin sahool-platform client for decision-service boundary calls.

P0 Decision / Outcome / Learning SoR Strangler:
- before cutover, sahool-platform remains the temporary authoritative writer and mirrors here;
- after DECISION_SERVICE_SOR_ENABLED + real DB verification, decision-service owns persistence;
- sahool-platform keeps auth/rate-limit/BFF orchestration and calls this facade.
"""

from __future__ import annotations

import os
from datetime import datetime
from functools import lru_cache
from typing import Any

from shared.security.decision_service_auth import (
    DecisionServiceAuthUnavailable,
    decision_service_auth_headers,
)

# NOTE: fastapi is imported lazily inside the functions that raise/catch HTTPException.

DEFAULT_DECISION_SERVICE_URL = "http://sahool-decision-service:8160"


@lru_cache(maxsize=1)
def _decision_tls_context():
    """Load the CA bundle once per process, without sharing cookies or tenant headers."""
    import httpx

    return httpx.create_ssl_context(trust_env=False)


def decision_service_url() -> str:
    return os.getenv("DECISION_SERVICE_URL", DEFAULT_DECISION_SERVICE_URL).rstrip("/")


def decision_service_headers(
    *,
    tenant_id: str | None = None,
    authorization: str | None = None,
    reviewed_by: str | None = None,
    created_by: str | None = None,
    authorized_by: str | None = None,
    verified_by: str | None = None,
    attributed_by: str | None = None,
    evaluated_by: str | None = None,
    decided_by: str | None = None,
    requested_by: str | None = None,
    recorded_by: str | None = None,
    approver_authorization: str | None = None,
) -> dict[str, str]:
    # The legacy authorization argument is accepted for caller compatibility.
    # End-user JWTs are verified at the API boundary; this hop uses service auth.
    try:
        headers = decision_service_auth_headers()
    except DecisionServiceAuthUnavailable as exc:
        from fastapi import HTTPException

        raise HTTPException(status_code=503, detail=str(exc)) from exc
    if tenant_id:
        headers["X-Tenant-Id"] = str(tenant_id)
    if reviewed_by:
        headers["X-Reviewed-By"] = str(reviewed_by)
    if created_by:
        headers["X-Created-By"] = str(created_by)
    if authorized_by:
        headers["X-Authorized-By"] = str(authorized_by)
    if verified_by:
        headers["X-Verified-By"] = str(verified_by)
    if attributed_by:
        headers["X-Attributed-By"] = str(attributed_by)
    if evaluated_by:
        headers["X-Evaluated-By"] = str(evaluated_by)
    if decided_by:
        headers["X-Decided-By"] = str(decided_by)
    if requested_by:
        headers["X-Requested-By"] = str(requested_by)
    if recorded_by:
        headers["X-Recorded-By"] = str(recorded_by)
    if approver_authorization:
        # The user's own access token, verified again by decision-service (ADR-0053). Never in
        # Authorization, which carries the service credential on this hop.
        headers["X-Approver-Authorization"] = str(approver_authorization)
    return headers


def _detail_from_response(resp: Any) -> Any:
    try:
        return resp.json()
    except Exception:  # noqa: BLE001
        return getattr(resp, "text", "decision-service returned an error")


async def decision_get_json(
    path: str,
    *,
    tenant_id: str | None = None,
    authorization: str | None = None,
    evaluated_by: str | None = None,
    params: dict[str, Any] | None = None,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    import httpx
    from fastapi import HTTPException

    url = f"{decision_service_url()}/{path.lstrip('/')}"
    try:
        async with httpx.AsyncClient(
            timeout=timeout_s, trust_env=False, verify=_decision_tls_context()
        ) as client:
            resp = await client.get(
                url,
                params=params or {},
                headers=decision_service_headers(
                    tenant_id=tenant_id,
                    authorization=authorization,
                    **({"evaluated_by": evaluated_by} if evaluated_by else {}),
                ),
            )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502, detail=f"decision-service غير متاح: {type(exc).__name__}"
        ) from exc
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=_detail_from_response(resp))
    data = resp.json()
    return data if isinstance(data, dict) else {"value": data}


def owner_write_confirmed(result: dict[str, Any], *, decision_id: str, tenant: str) -> bool:
    """True only when decision-service proves it persisted this decision for this tenant."""
    return (
        result.get("authoritative") is True
        and result.get("persisted") is True
        and result.get("decision_id") == decision_id
        and result.get("tenant_id") == tenant
    )


async def read_decision_owner(
    path: str,
    user: Any,
    params: dict[str, Any],
    *,
    decode_decisions: bool = False,
    **identity: str,
) -> dict[str, Any]:
    """Authoritative read from decision-service for this user's tenant only.

    503 unless the owner says it is authoritative for exactly this tenant; 502 when the
    owner answers for another decision/field than the one asked for.
    """
    import json

    from fastapi import HTTPException

    tenant = str(user.tenant_id)
    query = {k: v for k, v in params.items() if v is not None}
    result = await decision_get_json(path, tenant_id=tenant, params=query)
    if result.get("authoritative") is not True or result.get("tenant_id") != tenant:
        raise HTTPException(503, "authoritative decision read unavailable for tenant")
    for key, expected in identity.items():
        if result.get(key) != expected:
            raise HTTPException(502, f"{key} lineage identity mismatch")
    if decode_decisions:
        for row in result.get("decisions") or []:
            if isinstance(row.get("decision_value"), str):
                row["decision_value"] = json.loads(row["decision_value"])
    return result


async def decision_post_json(
    path: str,
    payload: dict[str, Any],
    *,
    tenant_id: str | None = None,
    authorization: str | None = None,
    reviewed_by: str | None = None,
    created_by: str | None = None,
    authorized_by: str | None = None,
    verified_by: str | None = None,
    attributed_by: str | None = None,
    evaluated_by: str | None = None,
    decided_by: str | None = None,
    requested_by: str | None = None,
    recorded_by: str | None = None,
    approver_authorization: str | None = None,
    assertion: dict[str, str] | None = None,
    timeout_s: float = 20.0,
) -> dict[str, Any]:
    import httpx
    from fastapi import HTTPException

    url = f"{decision_service_url()}/{path.lstrip('/')}"
    try:
        async with httpx.AsyncClient(
            timeout=timeout_s, trust_env=False, verify=_decision_tls_context()
        ) as client:
            resp = await client.post(
                url,
                json=payload,
                headers=(assertion or {})
                | decision_service_headers(
                    tenant_id=tenant_id,
                    authorization=authorization,
                    reviewed_by=reviewed_by,
                    created_by=created_by,
                    authorized_by=authorized_by,
                    verified_by=verified_by,
                    attributed_by=attributed_by,
                    evaluated_by=evaluated_by,
                    decided_by=decided_by,
                    requested_by=requested_by,
                    recorded_by=recorded_by,
                    approver_authorization=approver_authorization,
                ),
            )
    except httpx.HTTPError as exc:
        raise HTTPException(
            status_code=502, detail=f"decision-service غير متاح: {type(exc).__name__}"
        ) from exc
    if resp.status_code >= 400:
        raise HTTPException(status_code=resp.status_code, detail=_detail_from_response(resp))
    data = resp.json()
    return data if isinstance(data, dict) else {"value": data}


class AdviceChecked(dict):
    """A payload whose route already searched the caller's whole body and bound the receipt.

    The client forwards it without a second scan and lookup. Only a route's own code can make
    one: a request body never becomes this type, and a copy of it is an ordinary dict again.
    """


ADVICE_RECEIPT_SQL = """
SELECT event_id::text AS event_id, tenant_id::text AS tenant_id, entity_type, entity_id,
       actor_id, payload_hash, occurred_at,
       payload->>'field_id' AS field_id, payload->>'runtime' AS runtime,
       payload->'advisory_validation'->>'status' AS validation_status,
       payload->>'advice_dependencies' AS advice_dependencies,
       payload->>'field_material_digest' AS field_digest
  FROM events
 WHERE event_id = $1::uuid AND tenant_id = $2::uuid AND event_type = 'ai.suggestion.generated'
"""


async def advice_field_refusal(
    conn: Any,
    *,
    tenant_id: str,
    field_id: str | None,
    digest: str | None,
    dependencies: str | None = None,
) -> str | None:
    """Why advice stored with this ``digest`` of its field may not be acted on, or ``None``.

    The present state is compared with the one the advice was given about, so nothing depends on
    when a change was made or whether it left a record. Advice for the farm as a whole names no
    field, and nothing here can tell what it rests on.
    """
    from api.persisted_canonical_repositories import field_material_digest
    from shared.ai.advice_audit_receipt import FIELD_CHANGED, FIELD_NOT_RECORDED

    if field_id is None:
        return None
    if not digest:
        return FIELD_NOT_RECORDED
    present = await field_material_digest(conn, tenant_id=tenant_id, field_id=field_id)
    if present != digest:
        return FIELD_CHANGED
    from shared.ai.advice_audit_receipt import r36_profile_enabled

    if r36_profile_enabled():
        from api.lab_store import advice_field_dependencies

        if (
            not dependencies
            or await advice_field_dependencies(conn, tenant_id, field_id) != dependencies
        ):
            return "receipt_dependencies_changed"
    return None


async def asked_advice_refusal(
    conn: Any,
    question: dict[str, Any],
    tenant_id: str,
    *,
    starting: bool = True,
    attestation: dict[str, str] | None = None,
) -> str | None:
    """The answer to what decision-service cannot see: ``question`` names the receipt and its field,
    and what is being done, for the age the farm allows (ADR-0064). A setting that cannot be read
    raises: nobody may take it for unset. The settings are not even read for a stop, for which
    decision-service names no work, nor for what is over (``starting``): its start was asked."""
    from api.routers.internal_service import verify_advice_receipt
    from shared.agronomy.agronomic_settings import ADVICE_CLAIM, advice_age_keys, read_settings
    from shared.ai.advice_audit_receipt import AdviceReceiptRefused
    from shared.ai.advice_farm_age import OPERATIONS_KEY, farm_age_refusal

    receipt_id, field_id = str(question["receipt_id"]), str(question["field_id"])
    if not starting or question.get(OPERATIONS_KEY) == []:
        # A stop or a record of completed work verifies the existing field
        # binding and dependencies without requiring a fresh signed stamp.
        row = await conn.fetchrow(ADVICE_RECEIPT_SQL, receipt_id, tenant_id)
        if row is None:
            return "receipt_not_persisted"
        if row["field_id"] != field_id:
            return "field_mismatch"
        return await advice_field_refusal(
            conn,
            tenant_id=tenant_id,
            field_id=field_id,
            digest=row["field_digest"],
            dependencies=row.get("advice_dependencies"),
        )
    # Starting work requires the owner's complete current receipt proof.
    try:
        stamp = await verify_advice_receipt(
            conn, tenant_id=tenant_id, field_id=field_id, receipt_id=receipt_id
        )
    except AdviceReceiptRefused as exc:
        if exc.status_code >= 500:
            raise
        return exc.reason
    keys, broken = advice_age_keys(), set()
    wanted = list(keys.values())
    if attestation is not None:
        wanted.append(ADVICE_CLAIM)
    found = await read_settings(conn, tenant_id, field_id, wanted, broken=broken)
    limits = {kind: found[key] for kind, key in keys.items() if key in found}
    asked = question.get(OPERATIONS_KEY), datetime.fromisoformat(stamp["occurred_at"])
    if refusal := farm_age_refusal(limits, *asked):
        return refusal
    # A stored value that is no value stops the work it is for, and no other: under a limit that
    # no advice meets, is this work refused?
    if farm_age_refusal({kind: -1 for kind, key in keys.items() if key in broken}, *asked):
        raise ValueError("the farm's age of advice for this work is not a value")
    if attestation is not None:
        from shared.ai.advice_farm_age import FARM_DEADLINE_KEY, VALID_UNTIL_KEY, farm_deadline

        if ADVICE_CLAIM in broken:
            raise ValueError("unreadable farm claim policy")
        deadline = farm_deadline(limits, *asked)
        attestation[FARM_DEADLINE_KEY] = deadline
        # A rolling upgrade may still have a 042 decision owner. Keep its signed
        # wire key alongside the command-bound handoff for every finite limit.
        if deadline != "unlimited":
            attestation[VALID_UNTIL_KEY] = deadline
        if ADVICE_CLAIM in found:
            attestation["advice_claim_mode"] = (
                "earliest-v1" if found[ADVICE_CLAIM] == 1 else "request-only-v1"
            )
    return None


def advice_refusal_detail(reason: str) -> dict[str, str]:
    """What a person is told of an advice that may not be acted on."""
    from shared.ai.advice_audit_receipt import UNVERIFIED, AdviceReceiptRefused
    from shared.ai.advice_farm_age import FARM_AGE_REFUSED

    if not reason.startswith(f"{FARM_AGE_REFUSED}:"):
        return AdviceReceiptRefused(UNVERIFIED, reason).detail()
    detail = AdviceReceiptRefused(UNVERIFIED, FARM_AGE_REFUSED).detail()
    detail["message_ar"] = (
        f"عمر النصيحة تجاوز الحدّ المضبوط في إعدادات المزرعة ({reason.partition(':')[2]} ساعة). "
        "اطلب نصيحةً جديدة وسجّل قراراً جديداً."
    )
    return detail


async def _require_unchanged_field(question: dict[str, Any], tenant_id: str) -> dict[str, str]:
    """Answer decision-service: 409 when the advice no longer describes its field or is older than
    the farm allows, 503 when that cannot be read. Never "unchanged" for want of an answer."""
    from fastapi import HTTPException

    from api import platform_runtime
    from api.routers.internal_service import advice_gate_reader
    from shared.ai.advice_audit_receipt import CHECK_UNAVAILABLE

    try:
        async with platform_runtime.tenant_connection(advice_gate_reader(tenant_id)) as conn:
            signed: dict[str, str] = {}
            refusal = await asked_advice_refusal(conn, question, tenant_id, attestation=signed)
    except Exception as exc:  # noqa: BLE001 -- whatever went wrong, the field was not compared
        raise HTTPException(503, CHECK_UNAVAILABLE) from exc
    if refusal:
        raise HTTPException(409, advice_refusal_detail(refusal))
    return signed


async def bind_advice_payload(
    payload: dict[str, Any],
    *,
    carrier_key: str,
    tenant_id: str | None,
    beside: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """ADR-0055: an advice-derived record is stored or forwarded only with the owner's stamp.

    The cited receipt is resolved against the persisted advice event of this tenant and field
    (``internal_service.bind_advice_receipt``); anything else is an HTTP refusal. A record that
    does not cite advice is returned unchanged. The whole payload is searched, not the carrier
    alone. A route that writes the platform's own tables calls this before the write
    (``platform_sor`` is the default mode, and its mirror errors are swallowed); the client calls
    it for any other payload (``AdviceChecked``) before it reaches decision-service.
    """
    if isinstance(payload, AdviceChecked):
        return payload
    from fastapi import HTTPException

    from api.routers.internal_service import bind_advice_receipt
    from shared.ai.advice_audit_receipt import RECEIPT_KEY, AdviceReceiptRefused, check_advice_age

    carrier = payload.get(carrier_key)
    beside = {**{k: v for k, v in payload.items() if k != carrier_key}, "beside": beside}
    try:
        if not tenant_id:
            # Without a tenant nothing can be resolved; only advice citations are refused.
            from shared.ai.advice_audit_receipt import advice_citation, require_receipt_id

            citation = advice_citation(carrier, beside=beside)
            if citation.cited:
                require_receipt_id(citation)
                raise AdviceReceiptRefused("ADVICE_AUDIT_RECEIPT_UNVERIFIED", "tenant_missing")
            return payload
        bound = await bind_advice_receipt(
            carrier,
            tenant_id=str(tenant_id),
            field_id=payload.get("field_id"),
            beside=beside,
        )
        if bound is not carrier:
            check_advice_age(bound[RECEIPT_KEY], carrier, beside)
    except AdviceReceiptRefused as exc:
        raise HTTPException(status_code=exc.status_code, detail=exc.detail()) from exc
    return payload if bound is carrier else {**payload, carrier_key: bound}


async def bind_cited_advice(
    carrier: dict[str, Any], *, user: Any, field_id: str | None, beside: dict | None = None
) -> dict[str, Any]:
    """``bind_advice_payload`` for a route about to write a record this user sent."""
    payload = {"field_id": field_id, "carrier": carrier, "created_by": str(user.user_id)}
    bound = await bind_advice_payload(
        payload, carrier_key="carrier", tenant_id=str(user.tenant_id), beside=beside
    )
    return bound["carrier"]


async def cited_advice(
    carrier: dict[str, Any], *, user: Any, field_id: str | None, beside: dict | None = None
) -> dict[str, Any] | None:
    """The receipt id and the owner's stamp of a request that cites advice, else ``None``.

    For a route that does not store the carrier itself and must keep the citation it verified.
    """
    from shared.ai.advice_audit_receipt import RECEIPT_ID_KEY, RECEIPT_KEY

    bound = await bind_cited_advice(carrier, user=user, field_id=field_id, beside=beside)
    if bound is carrier:
        return None
    return {key: bound[key] for key in (RECEIPT_ID_KEY, RECEIPT_KEY)}


async def record_decision(
    payload: dict[str, Any], *, tenant_id: str | None = None
) -> dict[str, Any]:
    from shared.ai.advice_audit_receipt import seal_body

    payload = await bind_advice_payload(payload, carrier_key="decision_value", tenant_id=tenant_id)
    payload = seal_body(payload, "decision_value")
    return await decision_post_json("/v1/decisions/record", payload, tenant_id=tenant_id)


async def compose_context_snapshot(
    payload: dict[str, Any],
    *,
    tenant_id: str,
    requested_by: str,
) -> dict[str, Any]:
    """Persist the existing AC-1 historical context; this never creates a decision."""
    return await decision_post_json(
        "/v1/context-snapshots",
        payload,
        tenant_id=tenant_id,
        requested_by=requested_by,
        timeout_s=3.0,
    )


async def latest_vegetation_snapshot(
    *,
    tenant_id: str,
    field_id: str,
    season_id: str | None,
    available_before: str,
) -> dict[str, Any]:
    """AC-6 point-in-time read: newest vegetation snapshot available by the decision cutoff.
    decision-service answers 404 when none exists; never a substitute snapshot."""
    return await decision_get_json(
        "/v1/evidence/vegetation-snapshots/latest",
        tenant_id=tenant_id,
        params={
            "field_id": field_id,
            "available_before": available_before,
            **({"season_id": season_id} if season_id else {}),
        },
        timeout_s=3.0,
    )


def _http_reason(exc: Any) -> str:
    detail = getattr(exc, "detail", None)
    if isinstance(detail, dict):
        detail = detail.get("reason") or detail.get("code") or detail
    return f"{getattr(exc, 'status_code', '?')}:{detail}"


async def _compose_lineage(
    *,
    tenant_id: str,
    field_id: str,
    season_id: str | None,
    crop_id: str | None,
    cultivar_id: str | None,
    requested_by: str,
    build_payload: Any,
) -> Any:
    """The network half shared by every governed producer (irrigation route, W2-02 bridges).

    Composes only when the server-side composer is enabled (``AGRONOMIC_CONTEXT_COMPOSE_ENABLED``);
    otherwise nothing is called and, where AC-1 is enforced, the binding is blocked with that
    reason instead of failing in decision-service. ``build_payload(cutoff, soil_profile)`` returns
    the producer's ``ContextComposeIn`` body. Every identity comes from its owner; anything
    missing is named, never filled in.
    """
    from datetime import UTC, datetime

    from fastapi import HTTPException

    from api.agronomic_context_composer import (
        REQUIRED_LINEAGE_FIELDS,
        Ac1Binding,
        agronomic_context_compose_enabled,
        agronomic_context_required,
        canonical_soil_profile_for_context,
        lineage_binding,
    )
    from api.canonical_soil_state import resolve_canonical_soil_state

    detail: dict[str, Any] = {}
    context = vegetation = None
    if not agronomic_context_compose_enabled():
        # Nothing is attached while the operator has not enabled the composer: the request is
        # exactly what it was before, and an enforcing environment gets a named block.
        return Ac1Binding(
            record_fields={},
            missing=REQUIRED_LINEAGE_FIELDS,
            required=agronomic_context_required(),
            detail={
                "composer": "server-side composer disabled (AGRONOMIC_CONTEXT_COMPOSE_ENABLED)"
            },
        )
    if not season_id:
        detail["season_id"] = "no active season for the field"
    else:
        cutoff = datetime.now(UTC)
        soil_profile, soil_gap = canonical_soil_profile_for_context(
            await resolve_canonical_soil_state(tenant_id=tenant_id, field_id=field_id),
            cutoff=cutoff,
        )
        if soil_gap is not None:
            # Not fatal here: decision-service decides whether the profile is required and
            # names the violation; this records why none was attached.
            detail["soil_profile"] = soil_gap
        payload = build_payload(cutoff, soil_profile)
        try:
            context = await compose_context_snapshot(
                payload, tenant_id=tenant_id, requested_by=requested_by
            )
        except HTTPException as exc:
            detail["context"] = _http_reason(exc)
            if isinstance(exc.detail, dict) and exc.detail.get("violations"):
                detail["context_violations"] = exc.detail["violations"]
        try:
            vegetation = await latest_vegetation_snapshot(
                tenant_id=tenant_id,
                field_id=field_id,
                season_id=season_id,
                available_before=payload["decision_cutoff_time"],
            )
        except HTTPException as exc:
            detail["vegetation"] = (
                "no snapshot available by the cutoff"
                if exc.status_code == 404
                else _http_reason(exc)
            )
    return lineage_binding(
        season_id=season_id,
        crop_id=crop_id,
        cultivar_id=cultivar_id,
        context=context,
        vegetation=vegetation,
        required=agronomic_context_required(),
        detail=detail,
    )


async def irrigation_candidate_lineage(
    user: Any,
    field_id: str,
    season: Any,
    inputs: dict[str, Any],
    weather: dict[str, Any],
    et0: dict[str, Any],
    ledger_date: Any,
    days_since_sowing: Any,
) -> Any:
    """AC-1/AC-6 lineage for the field irrigation candidate (EX-WATER-01, path B)."""
    from core.season_phenology import resolve_crop_id

    from api.agronomic_context_composer import (
        irrigation_candidate_compose_payload,
        irrigation_candidate_features,
    )

    tenant_id = str(getattr(user, "tenant_id", "") or "")
    season_id = season.get("season_id") if season else None
    cultivar_id = season.get("cultivar") if season else None
    crop_id = resolve_crop_id(inputs.get("crop"))

    def _payload(cutoff: Any, soil_profile: Any) -> dict[str, Any]:
        return irrigation_candidate_compose_payload(
            tenant_id=tenant_id,
            field_id=field_id,
            season_id=season_id,
            cutoff=cutoff,
            inputs=inputs,
            ledger_date=ledger_date,
            soil_profile=soil_profile,
            features=irrigation_candidate_features(
                cutoff=cutoff,
                field_id=field_id,
                crop_id=crop_id,
                cultivar_id=cultivar_id,
                days_since_sowing=days_since_sowing,
                inputs=inputs,
                ledger_date=ledger_date,
                weather=weather,
                et0=et0,
            ),
        )

    return await _compose_lineage(
        tenant_id=tenant_id,
        field_id=field_id,
        season_id=season_id,
        crop_id=crop_id,
        cultivar_id=cultivar_id,
        requested_by=str(getattr(user, "user_id", "") or ""),
        build_payload=_payload,
    )


async def governed_candidate_lineage(
    *,
    tenant_id: str,
    field_id: str,
    season_id: str | None,
    crop: str | None,
    cultivar_id: str | None,
    producer: str,
    requested_by: str | None = None,
    features: list[dict[str, Any]] | tuple[dict[str, Any], ...] = (),
    history: dict[str, Any] | None = None,
) -> Any:
    """W2-02: the AC-1/AC-6 binding for a governed bridge (crop, water ledger, MPC).

    ``crop`` is resolved to its crop card; ``features`` are the producer's own stated values
    (group/name/value/unit), stamped with the producer as source and the cutoff as time.
    """
    from core.season_phenology import resolve_crop_id

    from api.agronomic_context_composer import producer_compose_payload, producer_features

    crop_id = resolve_crop_id(crop) if crop else None

    def _payload(cutoff: Any, soil_profile: Any) -> dict[str, Any]:
        return producer_compose_payload(
            tenant_id=tenant_id,
            field_id=field_id,
            season_id=season_id,
            cutoff=cutoff,
            unheld_reason=f"not composed by {producer}",
            history=history,
            soil_profile=soil_profile,
            features=producer_features(
                cutoff=cutoff,
                producer=producer,
                crop_id=crop_id,
                cultivar_id=cultivar_id,
                features=features,
            ),
        )

    return await _compose_lineage(
        tenant_id=tenant_id,
        field_id=field_id,
        season_id=season_id,
        crop_id=crop_id,
        cultivar_id=cultivar_id,
        requested_by=requested_by or producer,
        build_payload=_payload,
    )


async def submit_governed_candidate(
    record_payload: dict[str, Any],
    binding: Any,
    *,
    tenant_id: str | None,
    record: Any = None,
) -> dict[str, Any]:
    """W2-02: record a governed candidate with its AC-1 lineage, or name why it cannot be.

    Returns ``{"status": "recorded", "record": <decision-service answer>, "lineage": ...}``, or
    ``{"status": "blocked:lineage_missing", "missing": [...], "lineage": ...}`` — never a 422:
    a blocked binding submits nothing, and decision-service's own AC-1 refusal (it enforces
    where this process did not expect it) is mapped to the same state. A refusal of the lineage
    itself (stale or mismatched snapshot, season mismatch) is
    ``{"status": "blocked:lineage_rejected", "reason": <code>}``. Any other error is raised
    unchanged. ``record`` lets a bridge keep its own (patchable) recorder.
    """
    from fastapi import HTTPException

    from api.agronomic_context_composer import (
        lineage_missing_result,
        lineage_rejected_result,
        lineage_rejection_reason,
    )

    if binding.blocked:
        return lineage_missing_result(binding)
    recorder = record or record_decision
    try:
        result = await recorder({**record_payload, **binding.record_fields}, tenant_id=tenant_id)
    except HTTPException as exc:
        if binding.refusal(exc.status_code, exc.detail) is not None:
            return lineage_missing_result(binding, exc.detail.get("missing"))
        reason = lineage_rejection_reason(exc.status_code, exc.detail)
        if reason is None:
            raise
        return lineage_rejected_result(binding, reason)
    return {"status": "recorded", "record": result, "lineage": binding.report()}


async def list_review_queue(
    *,
    tenant_id: str | None = None,
    limit: int = 100,
    field_id: str | None = None,
    season_id: str | None = None,
    workflow: str | None = None,
    evaluated_by: str | None = None,
) -> dict[str, Any]:
    """WX-10.8 authoritative pending-candidate queue owned by decision-service."""
    return await decision_get_json(
        "/v1/decisions/review-queue",
        tenant_id=tenant_id,
        **({"evaluated_by": evaluated_by} if evaluated_by else {}),
        params={
            "limit": limit,
            **({"workflow": workflow} if workflow else {}),
            **({"field_id": field_id, "season_id": season_id} if field_id and season_id else {}),
        },
    )


def require_authoritative_response(
    result: Any,
    *,
    tenant_id: str,
    required: tuple[str, ...],
    proof_name: str,
    **expected: Any,
) -> None:
    """Bind a persisted command proof to its authenticated caller and request."""
    from fastapi import HTTPException

    proven = (
        isinstance(result, dict)
        and result.get("authoritative") is True
        and result.get("persisted") is True
        and result.get("tenant_id") == tenant_id
        and all(bool(result.get(key)) for key in required)
    )
    differing = {
        key for key, value in expected.items() if not (proven and result.get(key) == value)
    }
    if (
        proven
        and differing == {"requested_by"}
        and result.get("requested_by")
        and result.get("replay") is True
    ):
        # The service says it stored this very request before, for a colleague: asking again
        # will not change it, which is what a 503 would invite. A new record that names
        # somebody else is a wrong record.
        raise HTTPException(
            status_code=409, detail=f"this {proof_name} was already made by another user"
        )
    if not proven or differing:
        raise HTTPException(
            status_code=503,
            detail=f"decision-service did not prove an authoritative {proof_name}",
        )


def validate_review_queue(
    result: dict[str, Any], tenant: str, field_id: str | None, season_id: str | None
) -> None:
    """Fail closed (503) unless the queue is authoritative for this tenant and, when a field
    is asked for, every item names that field and season (column or embedded value)."""
    from fastapi import HTTPException

    if not (
        result.get("authoritative") is True
        and result.get("persisted") is True
        and result.get("tenant_id") == tenant
    ):
        raise HTTPException(status_code=503, detail="non-authoritative review queue rejected")
    items = result.get("items")
    if not isinstance(items, list) or result.get("count") != len(items):
        raise HTTPException(status_code=503, detail="invalid authoritative review queue contract")
    if not field_id:
        return
    for item in items:
        if not isinstance(item, dict) or item.get("field_id") != field_id:
            raise HTTPException(status_code=503, detail="review queue field mismatch")
        value = item.get("decision_value")
        embedded = value.get("season_id") if isinstance(value, dict) else None
        if item.get("season_id") is None and embedded is None:
            raise HTTPException(status_code=503, detail="review queue season missing")
        if any(v is not None and v != season_id for v in (item.get("season_id"), embedded)):
            raise HTTPException(status_code=503, detail="review queue season mismatch")


async def get_decision_agronomic_evidence(
    decision_id: str, *, tenant_id: str | None = None
) -> dict[str, Any]:
    """Phase E — authoritative read of one decision's agronomic evidence chain
    (context/historical/manifest/vegetation). decision-service owns the truth;
    mirror mode is a 503 there and propagates here untouched."""
    return await decision_get_json(
        f"/v1/decisions/{decision_id}/agronomic-evidence",
        tenant_id=tenant_id,
    )


async def review_decision(
    decision_id: str,
    payload: dict[str, Any],
    *,
    tenant_id: str | None = None,
    reviewed_by: str | None = None,
    approver_authorization: str | None = None,
) -> dict[str, Any]:
    """WX-10.7 — reviewer/policy action on a pending_approval candidate. decision-service owns
    the authoritative transition; this facade only transports (it must NOT synthesize
    authoritative/persisted — those are proven by the service response)."""
    return await decision_post_json(
        f"/v1/decisions/{decision_id}/review",
        payload,
        tenant_id=tenant_id,
        reviewed_by=reviewed_by,
        approver_authorization=approver_authorization,
    )


async def get_execution_plan_state(
    execution_plan_id: str, *, tenant_id: str | None = None
) -> dict[str, Any]:
    """Read the manual execution plan from its owner, bound to the requested tenant and plan."""
    from fastapi import HTTPException

    if not tenant_id:
        raise HTTPException(status_code=503, detail="execution plan tenant required")
    result = await decision_get_json(
        f"/v1/execution-plans/{execution_plan_id}",
        tenant_id=tenant_id,
    )
    if result.get("authoritative") is not True or result.get("tenant_id") != tenant_id:
        raise HTTPException(
            status_code=503, detail="authoritative execution plan unavailable for tenant"
        )
    if result.get("execution_plan_id") != execution_plan_id:
        raise HTTPException(status_code=502, detail="execution plan lineage identity mismatch")
    return result


async def create_execution_plan(
    decision_id: str,
    payload: dict[str, Any],
    *,
    tenant_id: str | None = None,
    created_by: str | None = None,
) -> dict[str, Any]:
    """WX-10.9 thin transport; decision-service owns validation and persistence."""
    return await decision_post_json(
        f"/v1/decisions/{decision_id}/execution-plan",
        payload,
        tenant_id=tenant_id,
        created_by=created_by,
    )


async def authorize_dispatch(
    execution_plan_id: str,
    payload: dict[str, Any],
    *,
    tenant_id: str | None = None,
    authorized_by: str | None = None,
) -> dict[str, Any]:
    """WX-10.10 thin transport; decision-service owns authorization persistence."""
    return await decision_post_json(
        f"/v1/execution-plans/{execution_plan_id}/authorize-dispatch",
        payload,
        tenant_id=tenant_id,
        authorized_by=authorized_by,
    )


def can_sign_ledger_version() -> bool:
    """The bearer decision-service already knows this caller by signs the word on a ledger row,
    and the one on a field that has not changed since the advice.
    One too short for a signature vouches for nothing."""
    return len(os.getenv("DECISION_SERVICE_TOKEN", "").strip()) >= 32


async def create_execution_request(
    dispatch_authorization_id: str,
    payload: dict[str, Any],
    *,
    tenant_id: str | None = None,
    requested_by: str | None = None,
    ledger_version: str | None = None,
) -> dict[str, Any]:
    """WX-10.11a thin transport; decision-service owns authoritative persistence.

    ``ledger_version``: the version of its ledger row the platform has just found unchanged. It is
    signed with the path, so it holds for this authorization, tenant and minute only.

    For a decision that cites advice the owner asks whether the field is still the one the advice
    was about. It is answered here, for every caller, and asked again with the answer.
    """
    from shared import water_ledger_version as ledger_versions

    return await _post_with_advice_check(
        f"/v1/dispatch-authorizations/{dispatch_authorization_id}/execute",
        payload,
        words={} if ledger_version is None else {ledger_versions.KEY: ledger_version},
        tenant_id=tenant_id,
        requested_by=requested_by,
    )


async def _post_with_advice_check(
    path: str,
    payload: dict[str, Any],
    *,
    words: dict[str, str],
    tenant_id: str | None,
    **actor: str | None,
) -> dict[str, Any]:
    """Only the platform can bind a fresh field check to this tenant and request path."""
    from urllib.parse import urlencode

    from fastapi import HTTPException

    from shared import water_ledger_version as ledger_versions
    from shared.ai import advice_audit_receipt as advice
    from shared.security.tenant_assertion_headers import tenant_assertion_headers

    async def ask(**answer: str) -> dict[str, Any]:
        params = {**words, **answer}
        if not params:
            return await decision_post_json(path, payload, tenant_id=tenant_id, **actor)
        signed_path = f"{path}?{urlencode(params)}"
        assertion = tenant_assertion_headers(
            key=os.getenv("DECISION_SERVICE_TOKEN", "").strip(),
            key_id="current",
            service=ledger_versions.SERVICE,
            tenant_id=str(tenant_id),
            method="POST",
            path=signed_path,
        )
        return await decision_post_json(
            signed_path, payload, tenant_id=tenant_id, assertion=assertion, **actor
        )

    try:
        return await ask()
    except HTTPException as exc:
        # The client raises with the owner's whole answer: {"detail": {"reason": ...}}.
        question = exc.detail.get("detail") if isinstance(exc.detail, dict) else None
        unchecked = isinstance(question, dict) and question.get("reason") == advice.FIELD_UNCHECKED
        if exc.status_code != 409 or not unchecked:
            raise
    if not tenant_id or not can_sign_ledger_version():
        raise HTTPException(503, advice.CHECK_UNAVAILABLE)
    from shared.ai.advice_farm_age import request_binding

    signed = await _require_unchanged_field(question, str(tenant_id)) or {}
    if signed:
        signed["advice_request_binding"] = request_binding(payload)
    return await ask(**{advice.FIELD_UNCHANGED_KEY: str(question["receipt_id"]), **signed})


async def list_live_automatic_runs(*, tenant_id: str) -> list[dict[str, Any]]:
    """The tenant's sealed runs that nobody has ended yet, oldest first, from their owner."""
    from fastapi import HTTPException

    result = await decision_get_json(
        "/v1/automatic-runs/live", tenant_id=tenant_id, params={"limit": 200}
    )
    if result.get("authoritative") is not True or result.get("tenant_id") != tenant_id:
        raise HTTPException(status_code=503, detail="authoritative run list unavailable")
    return result["items"]


async def end_automatic_run(
    dispatch_authorization_id: str,
    reason: str,
    *,
    tenant_id: str,
    ended_by: str,
    last_opening: int | None = None,
) -> dict[str, Any]:
    """End a sealed run, once. It closes no valve.

    ``last_opening``: end it only if no later opening was asked for (409 otherwise)."""
    return await decision_post_json(
        f"/v1/dispatch-authorizations/{dispatch_authorization_id}/automatic-run/end",
        {"reason": reason, **({} if last_opening is None else {"last_opening": last_opening})},
        tenant_id=tenant_id,
        requested_by=ended_by,
    )


async def verify_execution_outcome(
    execution_request_id: str,
    payload: dict[str, Any],
    *,
    tenant_id: str | None = None,
    verified_by: str | None = None,
) -> dict[str, Any]:
    """WX-10.12 thin transport; decision-service owns canonical outcome verification."""
    return await decision_post_json(
        f"/v1/execution-requests/{execution_request_id}/verify-outcome",
        payload,
        tenant_id=tenant_id,
        verified_by=verified_by,
    )


async def create_learning_attribution(
    outcome_id: str,
    payload: dict[str, Any],
    *,
    tenant_id: str | None = None,
    attributed_by: str | None = None,
) -> dict[str, Any]:
    """WX-10.13 thin transport; decision-service owns immutable attribution lineage."""
    return await decision_post_json(
        f"/v1/outcomes/{outcome_id}/learning-attribution",
        payload,
        tenant_id=tenant_id,
        attributed_by=attributed_by,
    )


async def record_dispatch_decision(
    payload: dict[str, Any], *, tenant_id: str | None = None
) -> dict[str, Any]:
    from shared.ai.advice_audit_receipt import seal_body

    payload = await bind_advice_payload(payload, carrier_key="command", tenant_id=tenant_id)
    payload = seal_body(payload, "command")
    return await decision_post_json("/v1/dispatch/decisions", payload, tenant_id=tenant_id)


async def record_outcome(
    payload: dict[str, Any], *, tenant_id: str | None = None
) -> dict[str, Any]:
    return await decision_post_json("/v1/outcomes/record", payload, tenant_id=tenant_id)


async def record_recommendation_outcome(
    payload: dict[str, Any], *, tenant_id: str | None = None
) -> dict[str, Any]:
    return await decision_post_json("/v1/recommendation-outcomes", payload, tenant_id=tenant_id)


async def record_learning_update(
    payload: dict[str, Any], *, tenant_id: str | None = None
) -> dict[str, Any]:
    return await decision_post_json("/v1/learning/updates", payload, tenant_id=tenant_id)


async def get_learning_summary(
    *, tenant_id: str | None = None, field_id: str | None = None, season_id: str | None = None
) -> dict[str, Any]:
    return await decision_get_json(
        "/v1/learning/summary",
        tenant_id=tenant_id,
        params={"field_id": field_id, "season_id": season_id},
    )


async def get_decision_lineage(decision_id: str, *, tenant_id: str | None = None) -> dict[str, Any]:
    return await decision_get_json(f"/v1/decisions/{decision_id}/lineage", tenant_id=tenant_id)


# P4.6 read-side facade helpers.  These are intentionally thin; sahool-platform may shape
# BFF responses (auth/flag/validation) but must not own loop-table read semantics.
async def list_decisions(
    *,
    tenant_id: str | None = None,
    field_id: str | None = None,
    decision_type: str | None = None,
    limit: int = 50,
) -> dict[str, Any]:
    return await decision_get_json(
        "/v1/decisions",
        tenant_id=tenant_id,
        params={"field_id": field_id, "decision_type": decision_type, "limit": limit},
    )


async def get_field_lineage(
    field_id: str, *, tenant_id: str | None = None, limit: int = 50
) -> dict[str, Any]:
    return await decision_get_json(
        f"/v1/fields/{field_id}/lineage", tenant_id=tenant_id, params={"limit": limit}
    )


async def get_reconciled_outcomes(
    *, tenant_id: str | None = None, field_id: str | None = None, season_id: str | None = None
) -> dict[str, Any]:
    return await decision_get_json(
        "/v1/outcomes/reconciled",
        tenant_id=tenant_id,
        params={"field_id": field_id, "season_id": season_id},
    )


async def get_calibration_dataset(
    *,
    model_id: str,
    feature_set_id: str | None = None,
    field_id: str | None = None,
    season_id: str | None = None,
    limit: int = 500,
    tenant_id: str | None = None,
) -> dict[str, Any]:
    """WX-11.1 thin transport for the authoritative read-only calibration dataset."""
    return await decision_get_json(
        "/v1/learning/calibration-dataset",
        tenant_id=tenant_id,
        params={
            "model_id": model_id,
            "feature_set_id": feature_set_id,
            "field_id": field_id,
            "season_id": season_id,
            "limit": limit,
        },
    )


async def create_model_evaluation_run(
    payload: dict[str, Any], *, tenant_id: str | None = None, evaluated_by: str | None = None
) -> dict[str, Any]:
    """WX-11.2 thin transport for immutable evaluation-run registration."""
    return await decision_post_json(
        "/v1/learning/evaluation-runs", payload, tenant_id=tenant_id, evaluated_by=evaluated_by
    )


async def create_model_promotion_decision(
    payload: dict[str, Any], *, tenant_id: str | None = None, decided_by: str | None = None
) -> dict[str, Any]:
    """WX-11.3 thin transport for immutable governed promotion decisions."""
    return await decision_post_json(
        "/v1/learning/promotion-decisions", payload, tenant_id=tenant_id, decided_by=decided_by
    )


async def create_model_activation_request(
    payload: dict[str, Any], *, tenant_id: str | None = None, requested_by: str | None = None
) -> dict[str, Any]:
    """WX-11.4 thin transport for immutable pending activation requests."""
    return await decision_post_json(
        "/v1/learning/activation-requests", payload, tenant_id=tenant_id, requested_by=requested_by
    )


async def review_model_activation_request(
    activation_request_id: str,
    payload: dict[str, Any],
    *,
    tenant_id: str | None = None,
    reviewed_by: str | None = None,
) -> dict[str, Any]:
    """WX-11.5 thin transport for governed activation approval/rejection."""
    return await decision_post_json(
        f"/v1/learning/activation-requests/{activation_request_id}/review",
        payload,
        tenant_id=tenant_id,
        reviewed_by=reviewed_by,
    )


async def claim_model_registry_activation_command(
    command_id: str, payload: dict[str, Any], *, tenant_id: str | None = None
) -> dict[str, Any]:
    return await decision_post_json(
        f"/v1/learning/activation-commands/{command_id}/claim", payload, tenant_id=tenant_id
    )


async def record_model_registry_activation_receipt(
    command_id: str,
    payload: dict[str, Any],
    *,
    tenant_id: str | None = None,
    recorded_by: str | None = None,
) -> dict[str, Any]:
    return await decision_post_json(
        f"/v1/learning/activation-commands/{command_id}/receipt",
        payload,
        tenant_id=tenant_id,
        recorded_by=recorded_by,
    )


async def create_model_registry_rollback_command(
    receipt_id: str,
    payload: dict[str, Any],
    *,
    tenant_id: str | None = None,
    requested_by: str | None = None,
) -> dict[str, Any]:
    return await decision_post_json(
        f"/v1/learning/activation-receipts/{receipt_id}/rollback-command",
        payload,
        tenant_id=tenant_id,
        requested_by=requested_by,
    )


async def submit_irrigation_candidate(payload: dict, tenant_id: str | None) -> dict:
    """يقدّم مرشَّح الريّ إلى خدمة القرار (تسجيل معلَّق للموافقة) — لا ينفّذ.

    يُسجّل قراراً معلَّقاً (pending_approval) فقط؛ التنفيذ المحروس (حواجز + human-in-loop +
    طابور) يبقى في مسار decision_dispatch. تعذّر الخدمة ⇒ HTTPException.
    """
    return await record_decision(payload, tenant_id=tenant_id)


async def mirror_committed_weather_decisions(tenant_id: str, payloads: list[dict]) -> None:
    import logging

    for payload in payloads:
        try:
            await record_decision(payload, tenant_id=tenant_id)
        except Exception as exc:  # noqa: BLE001 — local decision and event committed together
            logging.getLogger(__name__).warning(
                "decision-service mirror failed for committed weather decision %s (%s)",
                payload.get("decision_id", "unknown"),
                type(exc).__name__,
            )
