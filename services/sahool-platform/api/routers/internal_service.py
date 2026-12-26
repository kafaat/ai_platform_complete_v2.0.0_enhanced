"""Internal service-to-service platform routes.

Extracted from api.main as a P1 residual-bootstrap decomposition step. These
routes remain service-token protected and preserve their paths/contracts.
"""

from __future__ import annotations

import asyncio
from typing import Annotated

from core.authorization import Permission
from core.canonical_field_state import compose_canonical_field_state
from core.canonical_schemas import UserRole, UserSchema
from fastapi import APIRouter, Depends, Header, HTTPException, Query, Request, Response

from api import api_models, platform_runtime, soil_hydraulic_client
from api.connection_lease import TenantConnectionLease, released
from api.farm_scope import (
    allowed_on_server_farm,
    enforcement_requested,
    require_server_farm_scope,
)
from api.persisted_canonical_repositories import log_contradicting_schedules
from api.service_token_auth import (
    _require_service_token,
    verify_actuator_water_preopen,
    verify_platform_internal_tenant,
)
from shared.agronomy.scheduled_depth import DEPTH_BEHIND_VOLUME_SQL

router = APIRouter()


_require_internal_field_view = platform_runtime.require_permission(
    Permission.FIELD_VIEW, strict_revocation=True
)


def _service_user(tenant_id: str, user_id: str) -> UserSchema:
    return UserSchema(tenant_id=tenant_id, user_id=user_id, role=UserRole.VIEWER, name_ar="")


def _internal_actor(
    request: Request,
    tenant_id: str,
    *,
    require_field_access: bool,
    service_id: str = "service:internal",
) -> UserSchema:
    """Resolve the actor after the caller has verified the signed tenant assertion."""
    credentials = request.headers.getlist("authorization")
    if not credentials:
        if require_field_access and enforcement_requested():
            raise HTTPException(401, "field_actor_required")
        return _service_user(tenant_id, service_id)
    if len(credentials) != 1:
        raise HTTPException(401, "invalid_field_actor")

    actor = platform_runtime.get_current_user(authorization=credentials[0], request=request)
    expected_users = request.headers.getlist("x-user-id")
    if str(actor.tenant_id) != tenant_id or (
        expected_users and expected_users != [str(actor.user_id)]
    ):
        raise HTTPException(403, "field_actor_scope_mismatch")
    if require_field_access:
        _require_internal_field_view(user=actor, request=request)
    return actor


async def _check_field_access(conn, actor: UserSchema, field_id: str) -> None:
    if enforcement_requested() and not actor.farm_scope_loaded:
        raise HTTPException(503, "farm_scope_unavailable")
    await platform_runtime._assert_field_in_tenant(conn, field_id)


# NOTE: the tenant-scoped internal field READ routes (GET /api/v1/internal/fields
# and /api/v1/internal/fields/{field_id}) were MOVED off the platform to the new
# field-management-service (the declared owner of the `fields` table per
# docs/architecture/db_ownership.yml). vegetation-analysis now reads fields from
# FIELD_SERVICE_URL/internal/fields[...] with its service token. Keeping those reads
# here duplicated ownership and exceeded the platform route budget.


def _require_field_state_service(
    request: Request,
    tenant_id: str = Query(...),
    water_preopen: bool = Query(False),
    x_agent_token: str | None = Header(None, alias="X-Agent-Token"),
) -> None:
    if water_preopen:
        verify_actuator_water_preopen(request, tenant_id)
    else:
        _require_service_token(x_agent_token)


@router.get("/internal/fields/{field_id}/state")
async def internal_field_state(
    field_id: str,
    response: Response,
    tenant_id: str = Query(..., description="معرّف المستأجِر الصريح (خدمة-لخدمة)"),
    canonical: bool = Query(
        False,
        description="أرفِق canonical_field_state.v1 المُركَّب من منتجات المُلّاك.",
    ),
    twin: bool = Query(
        False,
        description="أرفِق Field Digital Twin مشتقاً فقط من canonical_field_state.",
    ),
    learning_model_id: str | None = Query(
        None,
        description=(
            "اختياري: أرفِق ملخص دليل التعلّم المتحقق لهذا الحقل من decision-service. "
            "لا fallback إلى execution_ledger."
        ),
    ),
    ai_context: bool = Query(False, description="Attach the platform-owned AI context and policy."),
    engine_proposals: bool = Query(
        False,
        description="F8: stored owner-engine proposals only, for specialist review (read-only).",
    ),
    request: Request = None,
    _: None = Depends(_require_field_state_service),
    water_preopen: bool = False,
    device_id: str | None = Query(None, min_length=1, max_length=128),
    duration_ms: int | None = Query(None, gt=0, le=1_800_000),
    execution_request_id: str | None = Query(None, min_length=1, max_length=128),
    dispatch_authorization_id: str | None = Query(None, min_length=1, max_length=128),
    execution_plan_id: str | None = Query(None, min_length=1, max_length=128),
    run_opening: int | None = Query(None, ge=1),
    replay_authorization: bool = False,
    reclamation_replay: bool = False,
    projection_read_only: bool = False,
    advice_receipt_id: str | None = None,
    agriai_farm_id: Annotated[str | None, Query(min_length=1, max_length=50)] = None,
):
    """الحالة القانونيّة للحقل لقنوات الخدمة (supervisor→guardrails).

    مع ``canonical=true`` يُرفَق ``canonical_field_state.v1`` المُركَّب من **منتَجات الحالة
    المتاحة فعلاً** في المنصّة، بلا مسار جديد (سابقة INT-004A).
    ``projection_read_only`` يحسب الإسقاط دون تحديث صفّ المالك.
    ``advice_receipt_id`` يُعيد ختم إيصال النصيحة لهذا الحقل وحده (قراءة، ADR-0055).

    حدّ صدق صريح: العقد يشترط ``weather`` و``water`` و``soil``؛ والمنصّة تُحلّ **الماء**
    (``api/canonical_water_state.py``)، و**التربة** (``api/canonical_soil_state.py`` — عميل
    HTTP لِـ``soil-service``'s ``/v1/fields/{field_id}/soil/profile``)، و**الطيف**
    (``api/canonical_spectral_state.py`` — منتَج raster المُتحقَّق، غير مشترط في العقد).

    الطقس يُحل الآن من ``weather-service /v1/weather/current`` عند مركز الحقل؛ ذلك المسار
    يجلب من المزوّد عند حافة مالك الطقس ثم يبني ``CanonicalWeatherState`` قبل إخراج الـview.
    المنصّة لا تعيد حساب أي حقيقة طقس: تقبل فقط view يحمل ``canonical_state_id`` ونسخة الحالة
    و``source_snapshot_id``؛ غياب أيٍّ منها يُعامل كغياب صريح ويُبقي الحالة fail-closed.
    """
    if water_preopen:
        if not (field_id and device_id and duration_ms) or len(field_id) > 128:
            raise HTTPException(422, "invalid_water_preopen_parameters")
        from api.irrigation_runtime_orchestrator import automatic_irrigation_preopen

        verdict = await automatic_irrigation_preopen(
            actor=_service_user(tenant_id, "service:actuator-water"),
            field_id=field_id,
            device_id=device_id,
            duration_ms=duration_ms,
            execution_request_id=execution_request_id,
            dispatch_authorization_id=dispatch_authorization_id,
            execution_plan_id=execution_plan_id,
            run_opening=run_opening,
        )
        response.headers["Cache-Control"] = "no-store"
        return verdict

    from api.field_state_projection import recompute_field_state

    # W0-05 (fields-5): the shared token says "a service"; the assertion says which tenant.
    await asyncio.to_thread(verify_platform_internal_tenant, request, tenant_id)
    if agriai_farm_id is not None:
        if request.headers.getlist("x-service-name") != ["supervisor-agent"]:
            raise HTTPException(403, "agriai_caller_forbidden")
        if not request.headers.getlist("authorization"):
            raise HTTPException(401, "field_actor_required")
        actor = await asyncio.to_thread(
            _internal_actor, request, tenant_id, require_field_access=True
        )
        _require_agriai_request(user=actor, request=request)
        return await _authorize_agriai_field(actor, field_id, agriai_farm_id)
    actor = await asyncio.to_thread(_internal_actor, request, tenant_id, require_field_access=True)
    if advice_receipt_id is not None:
        return await _advice_receipt_for_field(actor, field_id, advice_receipt_id)
    if engine_proposals and not (replay_authorization or projection_read_only):
        return {"engine_proposals": await _stored_engine_proposals(actor, field_id)}
    try:
        # Recheck farm grants and P3 before acquiring the projection lease (PERF-09).
        if replay_authorization and reclamation_replay:
            context = await soil_hydraulic_client.read_reclamation_context(actor, field_id)
            if not context:
                raise HTTPException(409, "advisor_soil_snapshot_unavailable")
        async with TenantConnectionLease(lambda: platform_runtime.tenant_connection(actor)) as conn:
            await _check_field_access(conn, actor, field_id)
            if replay_authorization:
                # A saved advisory still requires current field access. This path must
                # leave the projection unchanged and only read policy for voice replay.
                scope: dict[str, object] = {
                    "status": "authorized",
                    "field_id": field_id,
                    "tenant_id": tenant_id,
                    "user_id": actor.user_id,
                }
                if reclamation_replay:
                    scope["reclamation_digest"] = context[1]["evidence_digest"]
                if ai_context is True:
                    from core.ai_policy_envelope import (
                        build_ai_policy_envelope,
                        load_tenant_ai_policy_row,
                    )

                    policy_row = await load_tenant_ai_policy_row(conn, tenant_id)
                    scope["ai_policy_envelope"] = build_ai_policy_envelope(tenant_id, policy_row)
                return scope
            if projection_read_only:
                result = await recompute_field_state(conn, field_id, persist=False)
            else:
                result = await recompute_field_state(conn, field_id)
            need_canonical = canonical or twin or bool(learning_model_id)
            canonical_state = (
                await _compose_canonical(conn, tenant_id=tenant_id, field_id=field_id)
                if need_canonical
                else None
            )
            if conn.releases:
                await _check_field_access(conn, actor, field_id)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — أيّ خطأ DB ⇒ 503 موثَّق لا 500
        raise platform_runtime._db_unavailable("قراءة الحالة القانونيّة (خدمة)", e) from e
    context_pack = None
    if ai_context is True:
        from api.routers.field_ai_context import field_ai_context_pack

        context_pack = await field_ai_context_pack(
            field_id,
            days=730,
            include_weather=True,
            include_imagery=True,
            include_events=True,
            user=actor,
        )
        if hasattr(context_pack, "model_dump"):
            context_pack = context_pack.model_dump(mode="json")
    projection = {"projection_mode": "read_only"} if projection_read_only else {}
    if canonical_state is None and context_pack is None:
        return {**result["state"], **projection}

    # الحالة تُركَّب داخليّاً لتغذية التوأم/التعلّم، لكنّ إرفاقها في الاستجابة يحكمه
    # عقد المعاملَين وحدهما: canonical صراحةً، أو twin (المشتقّ منها فيرافقها دليلاً).
    response = {"state": result["state"], **projection}
    if context_pack is not None:
        response["ai_context_pack"] = context_pack
    if canonical or twin:
        response["canonical_field_state"] = canonical_state
    if twin:
        from dataclasses import asdict

        from core.field_digital_twin import build_field_twin_from_canonical_state

        response["field_twin"] = asdict(build_field_twin_from_canonical_state(canonical_state))

    if learning_model_id:
        from api.decision_service_client import get_calibration_dataset

        try:
            season_id = canonical_state.get("season_id")
            if not season_id:
                response["twin_learning_evidence"] = {
                    "available": False,
                    "source_authority": "decision-service/verified-calibration-dataset",
                    "reason": "authoritative_verified_dataset_unavailable:no_active_season",
                    "verified_outcome_count": 0,
                    "auto_promoted": False,
                }
                return response
            dataset = await get_calibration_dataset(
                model_id=learning_model_id,
                field_id=field_id,
                season_id=season_id,
                limit=500,
                tenant_id=tenant_id,
            )
            verified = dataset.get("authoritative") is True and dataset.get("read_only") is True
            response["twin_learning_evidence"] = {
                "available": verified,
                "source_authority": "decision-service/verified-calibration-dataset",
                "verified_outcome_count": int(dataset.get("count", 0)) if verified else 0,
                "weighted_success_rate": dataset.get("weighted_success_rate") if verified else None,
                "dataset_fingerprint": dataset.get("dataset_fingerprint") if verified else None,
                "agronomic_cohort_fingerprint": (
                    dataset.get("agronomic_cohort_fingerprint") if verified else None
                ),
                "by_decision_type": dataset.get("by_decision_type", {}) if verified else {},
                "auto_promoted": False,
            }
        except HTTPException as exc:
            response["twin_learning_evidence"] = {
                "available": False,
                "source_authority": "decision-service/verified-calibration-dataset",
                "reason": f"authoritative_verified_dataset_unavailable:{exc.status_code}",
                "verified_outcome_count": 0,
                "auto_promoted": False,
            }
    return response


@router.post("/internal/events/ai-advice")
async def internal_ai_advice_event(
    req: api_models.InternalAIAdviceEventRequest,
    request: Request,
    _: None = Depends(_require_service_token),
):
    """Record evidence-only AI advice as a domain event through the platform outbox."""
    # W0-05 (routes-5): the body's tenant_id must be the tenant the caller signed for.
    await asyncio.to_thread(verify_platform_internal_tenant, request, req.tenant_id)
    from shared.ai.advice_audit_receipt import r36_profile_enabled

    service_actor = _service_user(req.tenant_id, "service:ai_agronomist")
    actor = await asyncio.to_thread(
        _internal_actor,
        request,
        req.tenant_id,
        require_field_access=bool(req.field_id),
        service_id=service_actor.user_id,
    )
    payload = {
        "field_id": req.field_id,
        "question": req.question,
        "evidence_ids": req.evidence_ids,
        "confidence": req.confidence,
        "selected_imagery_date": req.selected_imagery_date,
        "endpoint_mode": req.endpoint_mode,
        "decision_authority": "field_intelligence_coordinator",
        "runtime": "ai_agronomist",
    }
    if req.answer_digest:
        # Which answer was shown, without its text (an answer with no model output has no other).
        payload["answer_digest"] = req.answer_digest
    validation = None
    try:
        async with TenantConnectionLease(lambda: platform_runtime.tenant_connection(actor)) as conn:
            if req.field_id:
                await _check_field_access(conn, actor, req.field_id)
            if req.model_output is not None:
                validation = await _preview_advice_facts(conn, req)
                payload["advisory_validation"] = validation
                if req.field_id and conn.releases:
                    await _check_field_access(conn, actor, req.field_id)
            # ADR-0055: one event per advice request. A replay of the same advice (same
            # caller, question, evidence, answer and validation outcome, same UTC day) returns
            # the receipt already persisted instead of writing a second event.
            entity_type = "field" if req.field_id else "tenant"
            entity_id = req.field_id or req.tenant_id
            payload["advice_fingerprint"] = advice_fingerprint(
                req, actor_id=str(actor.user_id), validation=validation
            )
            if req.field_id and r36_profile_enabled():
                from shared.ai.structured_advisory import digest

                dependencies = await _advice_dependencies(conn, req.tenant_id, req.field_id)
                payload["advice_dependencies"] = dependencies
                payload["advice_fingerprint"] = digest(
                    [payload["advice_fingerprint"], dependencies]
                )
            receipt = await _existing_advice_receipt(
                conn, req.tenant_id, entity_type, entity_id, payload["advice_fingerprint"]
            )
            deduplicated = receipt is not None
            if deduplicated:
                persisted = True
                validation = receipt["advisory_validation"]
            else:
                # غير حرج بالتصميم (تسجيلٌ للأثر لا كتابةُ عمل)، لكنّ الردّ يجب أن يقول ما
                # حدث فعلاً: كان ``ok: True`` ثابتاً حتّى حين ابتُلع فشلُ الإصدار (التدقيق
                # الموحَّد 2026-09-13، P0). المُستهلِك (ai_agronomist) يعرض ``persisted``.
                persisted = await platform_runtime._emit_domain_event(
                    conn,
                    service_actor,
                    "AI_SUGGESTION",
                    "field" if req.field_id else "tenant",  # literals: the CHECK contract test
                    entity_id,
                    payload,
                    critical=False,
                )
                if persisted:
                    # The receipt is the row itself, read back in the same transaction.
                    receipt = await _existing_advice_receipt(
                        conn, req.tenant_id, entity_type, entity_id, payload["advice_fingerprint"]
                    )
                    persisted = receipt is not None
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise platform_runtime._db_unavailable("تسجيل حدث مستشار الذكاء", e) from e
    return {
        "ok": bool(persisted),
        "persisted": bool(persisted),
        "reason": None if persisted else "outbox_emit_failed_non_critical",
        "event_type": "ai.suggestion.generated",
        "entity_id": req.field_id or req.tenant_id,
        # ADR-0055: the id a decision, approval or execution cites to enter a governed path.
        "receipt_id": receipt["event_id"] if persisted else None,
        "deduplicated": deduplicated,
        "advisory_validation": validation,
        "soil_sampling_plans": await _hand_plans_to_soil_service(req, persisted=bool(persisted)),
    }


# ── ADR-0055: advice audit receipts (the platform owns ``events``) ───────────────────────

_ADVICE_LOCK_SQL = "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))"

# Same UTC day as emit_event's historical dedup window; the fingerprint, not the payload
# text, decides whether two calls are the same advice.
_EXISTING_ADVICE_SQL = """
SELECT event_id::text AS event_id, payload->'advisory_validation' AS advisory_validation
  FROM events
 WHERE tenant_id = $1::uuid AND entity_type = $2 AND entity_id = $3
   AND event_type = 'ai.suggestion.generated'
   AND occurred_at >= (date_trunc('day', now() AT TIME ZONE 'UTC') AT TIME ZONE 'UTC')
   AND payload->>'advice_fingerprint' = $4
 ORDER BY occurred_at, event_id
 LIMIT 1
"""

# The tenant predicate holds even where RLS is not forced; another tenant's id is "not found".
_ADVICE_RECEIPT_SQL = """
SELECT event_id::text AS event_id, tenant_id::text AS tenant_id, entity_type, entity_id,
       actor_id, payload_hash, occurred_at,
       payload->>'field_id' AS field_id, payload->>'runtime' AS runtime,
       payload->>'advice_dependencies' AS advice_dependencies,
       payload->'advisory_validation'->>'status' AS validation_status
  FROM events
 WHERE event_id = $1::uuid AND tenant_id = $2::uuid AND event_type = 'ai.suggestion.generated'
"""


def advice_fingerprint(req, *, actor_id: str, validation: dict | None = None) -> str:
    """What makes two advice events the same advice: caller, question, evidence, output, the
    answer shown, and what the owner's validation said (a later verdict is a new event)."""
    from shared.ai.structured_advisory import digest

    return digest(
        {
            "tenant_id": req.tenant_id,
            "actor_id": actor_id,
            "field_id": req.field_id,
            "endpoint_mode": req.endpoint_mode,
            "question": req.question,
            "evidence_ids": list(req.evidence_ids),
            "confidence": req.confidence,
            "selected_imagery_date": req.selected_imagery_date,
            "model_output": None if req.model_output is None else digest(req.model_output),
            "answer_digest": req.answer_digest,
            "validation": [(validation or {}).get("status"), (validation or {}).get("reason")],
            "soil_sampling_plans": digest(req.soil_sampling_plans)
            if req.soil_sampling_plans
            else None,
        }
    )


async def _existing_advice_receipt(conn, tenant_id, entity_type, entity_id, fingerprint):
    # Serialize the same advice inside this transaction, then look for it.
    await conn.execute(_ADVICE_LOCK_SQL, f"ai-advice:{tenant_id}:{fingerprint}")
    row = await conn.fetchrow(_EXISTING_ADVICE_SQL, tenant_id, entity_type, entity_id, fingerprint)
    if row is None:
        return None
    validation = row["advisory_validation"]
    if isinstance(validation, str):
        import json

        validation = json.loads(validation)
    return {"event_id": row["event_id"], "advisory_validation": validation}


async def _advice_dependencies(conn, tenant_id: str, field_id: str) -> str:
    """Bind the owner event to field, active season and approved soil evidence."""
    from api.lab_store import latest_approved_soil_analysis
    from shared.ai.advice_audit_receipt import UNVERIFIED, AdviceReceiptRefused
    from shared.ai.structured_advisory import digest

    states = await conn.fetch(
        """SELECT f.row_version AS field_version, f.geometry_version, f.crop, f.soil_type,
                  f.area_ha, f.water_source, s.season_id, s.row_version AS season_version,
                  s.crops, s.sowing_date, s.season_end, s.irrigation_type
             FROM fields f LEFT JOIN seasons s
               ON s.tenant_id=f.tenant_id AND s.field_id=f.field_id AND s.status='active'
              AND s.sowing_date <= CURRENT_DATE
              AND (s.season_end IS NULL OR s.season_end >= CURRENT_DATE)
            WHERE f.tenant_id=$1::uuid AND f.field_id=$2 LIMIT 2""",
        tenant_id,
        field_id,
    )
    if not states:
        raise AdviceReceiptRefused(UNVERIFIED, "receipt_field_missing")
    if len(states) != 1:
        raise AdviceReceiptRefused(UNVERIFIED, "receipt_season_ambiguous")
    soil = await latest_approved_soil_analysis(conn, field_id=field_id, tenant_id=tenant_id)
    return digest({"state": dict(states[0]), "approved_soil": soil})


async def verify_advice_receipt(conn, *, tenant_id: str, field_id: str | None, receipt_id: str):
    """Owner lookup: the cited receipt is a persisted advice event of this tenant and field."""
    import re

    from shared.ai import advice_audit_receipt as contract

    row = await conn.fetchrow(_ADVICE_RECEIPT_SQL, receipt_id, tenant_id)
    if row is None:
        raise contract.AdviceReceiptRefused(contract.UNVERIFIED, "receipt_not_persisted")
    entity_id = row["entity_id"] if field_id else contract.canonical_tenant(row["entity_id"])
    entity = ("field", field_id) if field_id else ("tenant", row["tenant_id"])
    if (
        row["runtime"] != contract.ADVICE_RUNTIME
        or row["actor_id"] != contract.ADVICE_EVENT_ACTOR
        or not re.fullmatch(r"[a-f0-9]{64}", row["payload_hash"] or "")
    ):
        raise contract.AdviceReceiptRefused(contract.UNVERIFIED, "not_an_advice_receipt")
    if (row["field_id"] or None) != (field_id or None) or (row["entity_type"], entity_id) != entity:
        raise contract.AdviceReceiptRefused(contract.UNVERIFIED, "field_mismatch")
    contract.require_validated(row["validation_status"])
    if field_id and contract.r36_profile_enabled():
        current = await _advice_dependencies(conn, tenant_id, field_id)
        if row["advice_dependencies"] != current:
            raise contract.AdviceReceiptRefused(contract.UNVERIFIED, "receipt_dependencies_changed")
    return contract.signed_stamp(
        event_id=row["event_id"],
        tenant_id=row["tenant_id"],
        field_id=field_id,
        payload_hash=row["payload_hash"],
        occurred_at=row["occurred_at"].isoformat(),
        advisory_validation_status=row["validation_status"],
    )


async def resolve_advice_receipt(
    *, tenant_id: str, field_id: str | None, receipt_id: str, reader: UserSchema | None = None
) -> dict:
    """The owner's stamp for one cited receipt. Database failure is a 503, never "verified".

    ``reader`` is the person the stamp is read for; their access to the field is checked first.
    """
    from shared.ai import advice_audit_receipt as contract

    actor = reader or _service_user(tenant_id, "service:advice_receipt_gate")
    try:
        async with platform_runtime.tenant_connection(actor) as conn:
            if reader is not None:
                await _check_field_access(conn, reader, field_id)
            return await verify_advice_receipt(
                conn, tenant_id=tenant_id, field_id=field_id, receipt_id=receipt_id
            )
    except contract.AdviceReceiptRefused:
        raise
    except Exception as exc:  # noqa: BLE001 — the owner could not confirm: fail closed
        if reader is not None and isinstance(exc, HTTPException) and exc.status_code < 500:
            raise  # the reader may not see this field
        raise contract.AdviceReceiptRefused(
            contract.UNAVAILABLE, "owner_lookup_unavailable", status_code=503
        ) from exc


async def _advice_receipt_for_field(actor: UserSchema, field_id: str, receipt_id: str) -> dict:
    """The advisor's check before an approval is decided or resumed: the stamp, or 422/503."""
    from shared.ai import advice_audit_receipt as contract

    try:
        cited = contract.require_receipt_id(contract.AdviceCitation(True, receipt_id))
        stamped = await resolve_advice_receipt(
            tenant_id=str(actor.tenant_id), field_id=field_id, receipt_id=cited, reader=actor
        )
    except contract.AdviceReceiptRefused as exc:
        raise HTTPException(exc.status_code, exc.detail()) from exc
    return {contract.RECEIPT_KEY: stamped}


async def bind_advice_receipt(
    carrier: dict | None,
    *,
    tenant_id: str,
    field_id: str | None,
    created_by: str | None = None,
    provenance: dict | None = None,
    beside: dict | None = None,
) -> dict | None:
    """Stamp an advice-derived record with the owner's verification, or refuse it.

    A record that does not cite advice is returned unchanged. A client-supplied stamp is
    replaced by the owner's. Database failure fails closed (503), never as "verified".
    """
    from shared.ai import advice_audit_receipt as contract

    citation = contract.advice_citation(
        carrier, created_by=created_by, provenance=provenance, beside=beside
    )
    if not citation.cited:
        return carrier
    receipt_id = contract.require_receipt_id(citation)
    contract.require_same_field(citation, field_id)
    stamped = await resolve_advice_receipt(
        tenant_id=tenant_id, field_id=field_id, receipt_id=receipt_id
    )
    return {**(carrier or {}), contract.RECEIPT_ID_KEY: receipt_id, contract.RECEIPT_KEY: stamped}


# F8: the owner reads its own stored, recommendation-only irrigation schedules. SELECT only;
# the tenant is bound by RLS (tenant_connection) AND by this predicate.
_STORED_IRRIGATION_PROPOSALS_SQL = (
    """
SELECT schedule_id::text AS schedule_id, tenant_id::text AS tenant_id, field_id, season_id,
       solver_version, status, recommendation_only, execution_allowed, horizon_start,
       horizon_hours, initial_depletion_mm, required_refill_mm, scheduled_irrigation_mm,
       scheduled_volume_m3, schedule_digest, payload, created_at
  FROM hourly_irrigation_mpc_schedules AS s
 WHERE tenant_id = $1::uuid AND field_id = $2
   -- F8 is a current specialist review, not the historical economics reader.
   -- Check owner and payload in one snapshot before limiting eligible records.
   AND s.payload->'season_id' = to_jsonb(s.season_id)
   AND s.payload#>'{source_digests,water_state_digest}' = to_jsonb(s.water_state_digest::text)
   AND s.payload#>'{source_digests,irrigation_capability_digest}'
       = to_jsonb(s.irrigation_capability_digest::text)
   AND s.payload#>'{source_digests,commissioning_executability_digest}'
       = to_jsonb(s.commissioning_executability_digest::text)
   AND s.payload->'status' = to_jsonb(s.status)
   AND s.payload->'scheduled_irrigation_mm' = to_jsonb(s.scheduled_irrigation_mm)
   AND s.payload->'scheduled_volume_m3' = to_jsonb(s.scheduled_volume_m3)
   AND EXISTS (
       SELECT 1 FROM fields f
        WHERE f.tenant_id=s.tenant_id AND f.field_id=s.field_id
          AND (
              -- A genuine hold has no water volume to scale.
              (s.payload->>'decision'='hold' AND s.scheduled_irrigation_mm=0
               AND s.scheduled_volume_m3=0)
              OR (
                  s.payload->>'decision'='irrigate'
                  AND s.scheduled_irrigation_mm>0 AND s.scheduled_volume_m3>0
                  AND f.area_ha>0
                  -- Depth and volume are each rounded to six places per hour. The volume is
                  -- pumped water: it fills the gross depth.
                  AND abs(s.scheduled_volume_m3::numeric
                        - """
    + DEPTH_BEHIND_VOLUME_SQL
    + """ * 10 * f.area_ha)
                      <= (s.horizon_hours + 1) * 0.0000005 * (1 + 10 * f.area_ha)
              )
          )
   )
   AND s.season_id = (
       SELECT x.season_id FROM seasons x
        WHERE x.tenant_id = s.tenant_id AND x.field_id = s.field_id AND x.status = 'active'
        ORDER BY x.created_at DESC LIMIT 1
   )
 ORDER BY created_at DESC
 LIMIT 10
"""
)


async def load_stored_engine_proposals(conn, *, tenant_id: str, field_id: str) -> dict:
    """Proposals an owning engine already stored for this field — read, never computed."""
    from datetime import UTC, datetime
    from uuid import UUID

    from shared.ai import engine_proposal_review as review

    if not review.flag_enabled():
        return review.disabled_envelope(tenant_id=tenant_id, field_id=field_id)
    tenant_id = str(UUID(str(tenant_id)))
    rows = await conn.fetch(_STORED_IRRIGATION_PROPOSALS_SQL, tenant_id, field_id)
    await log_contradicting_schedules(conn, tenant_id=tenant_id, field_id=field_id)
    return review.build_review(rows, tenant_id=tenant_id, field_id=field_id, now=datetime.now(UTC))


async def _stored_engine_proposals(actor: UserSchema, field_id: str) -> dict:
    """F8 branch of the field-state route: stored proposals only, for specialist review.

    Returned alone (no field-state recompute) so this branch performs reads only. The flag is
    checked before a connection is opened; with it off the database is not touched.
    """
    from shared.ai import engine_proposal_review as review

    tenant_id = actor.tenant_id
    if not review.flag_enabled():
        return review.disabled_envelope(tenant_id=tenant_id, field_id=field_id)
    try:
        async with platform_runtime.tenant_connection(actor) as conn:
            await _check_field_access(conn, actor, field_id)
            return await load_stored_engine_proposals(conn, tenant_id=tenant_id, field_id=field_id)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — أيّ خطأ DB ⇒ 503 موثَّق لا 500
        raise platform_runtime._db_unavailable("قراءة مقترحات المحرّكات المخزَّنة (خدمة)", e) from e


async def _hand_plans_to_soil_service(req, *, persisted: bool) -> dict | None:
    """soil-service stores the plan copies (it owns them); the platform only forwards them.

    A stored plan is what a later lab sample is accepted against, so it enters a governed record:
    without the persisted advice event it is withheld (ADR-0055), and nothing was written.
    Non-critical for the advice event. A plan that did not reach soil-service is not resolvable,
    so a lab sample naming one of its points is refused later rather than stored unverified."""
    if not (req.field_id and req.soil_sampling_plans):
        return None
    if not persisted:
        return {"stored": 0, "withheld": "advice_receipt_not_persisted"}
    try:
        return await soil_hydraulic_client.store_sampling_plan_copies(
            tenant_id=req.tenant_id,
            field_id=req.field_id,
            plans=req.soil_sampling_plans,
            source="ai_agronomist.plan_soil_sampling",
        )
    except soil_hydraulic_client.SamplingPlanVerificationUnavailable as exc:
        return {"stored": 0, "error": str(exc)[:200]}


async def _preview_advice_facts(conn, req) -> dict:
    """Reload owner data after generation; no model-authored action can cross here."""
    from core.field_intelligence_coordinator import preview_model_advisory

    from shared.ai.structured_advisory import AdvisoryRejected, digest

    async def current_state(**scope):
        return await _compose_canonical(conn, **scope)

    async def owner_candidates(**_scope):
        # Model-selectable catalog: stays empty by owner decision (F8) — the model must not
        # choose an action. Stored engine proposals reach the chat for specialist review only,
        # through _stored_engine_proposals (engine_proposals=true), never through this path.
        return []

    try:
        if not req.field_id:
            raise AdvisoryRejected("field_id_required")
        result = await preview_model_advisory(
            req.model_output,
            tenant_id=req.tenant_id,
            field_id=req.field_id,
            load_current_canonical=current_state,
            load_owner_candidates=owner_candidates,
            evaluate_candidate=None,
        )
        return {"status": "verified", "model_output_digest": digest(req.model_output), **result}
    except AdvisoryRejected as exc:
        return {"status": "blocked", "reason": str(exc)}


async def _compose_canonical(conn, *, tenant_id: str, field_id: str) -> dict:
    """يُركّب canonical_field_state من المنتَجات المتاحة فعلاً — ولا يختلق الغائب.

    المنتَج الغائب يُمرَّر ``None`` فتُسمّيه النواة في ``limitations`` وتُسقِط
    ``operational_eligible``. البديل الوحيد المرفوض هو تلفيق منتَج بمخطّط صحيح ومحتوى
    مُختلَق لإرضاء العقد — وهو ما يجعل الحالة تبدو صالحة وهي ليست كذلك.
    """
    from datetime import UTC, datetime

    from api.canonical_soil_state import resolve_canonical_soil_state
    from api.canonical_spectral_state import resolve_canonical_spectral_state
    from api.canonical_water_state import resolve_canonical_water_state
    from api.persisted_canonical_repositories import load_active_season_id
    from api.weather_service_client import get_canonical_field_weather

    water = await resolve_canonical_water_state(conn, tenant_id=tenant_id, field_id=field_id)
    water_payload = water if isinstance(water, dict) else water.to_dict()
    if str(water_payload.get("schema_version") or "") == "":
        water_payload = None  # حمولة محجوبة بلا مخطّط ⇒ غياب مُعلَن لا قبول صامت

    # PERF-09: soil-service and raster-service are HTTP owners; a leased connection is handed
    # back to the pool while they answer. Nothing read above is written afterwards.
    async with released(conn):
        soil_payload = await resolve_canonical_soil_state(tenant_id=tenant_id, field_id=field_id)
        spectral_payload = await resolve_canonical_spectral_state(
            tenant_id=tenant_id, field_id=field_id
        )

    # Field coordinates are stored with the field and are the only spatial input here.
    # weather-service remains the owner of provider I/O and canonical weather semantics.
    coords = await conn.fetchrow(
        "SELECT lat, lon FROM fields WHERE field_id=$1 AND tenant_id=$2::uuid",
        field_id,
        tenant_id,
    )
    weather_payload = None
    if coords and coords["lat"] is not None and coords["lon"] is not None:
        async with released(conn):
            weather_payload = await get_canonical_field_weather(
                float(coords["lat"]), float(coords["lon"]), tenant_id=tenant_id
            )

    season_id = await load_active_season_id(conn, field_id=field_id)

    state = compose_canonical_field_state(
        field_id=field_id,
        season_id=season_id,
        as_of_time=datetime.now(UTC).isoformat(),
        water=water_payload,
        soil=soil_payload,
        weather=weather_payload,
        spectral=spectral_payload,
    )
    return state.to_dict()


_require_agriai_request = platform_runtime.require_permission(
    Permission.RECOMMENDATION_REQUEST, strict_revocation=True
)


async def _authorize_agriai_field(actor: UserSchema, field_id: str, expected_farm: str) -> dict:
    """Verify the current field-to-farm relationship and the actor's current grant."""
    try:
        async with platform_runtime.tenant_connection(actor) as conn:
            await require_server_farm_scope(conn, actor)
            farm_id = await conn.fetchval(
                """SELECT f.farm_id FROM fields f
                   JOIN farms p ON p.tenant_id = f.tenant_id AND p.farm_id = f.farm_id
                   WHERE f.tenant_id = $1::uuid AND f.field_id = $2""",
                str(actor.tenant_id),
                field_id,
            )
            if farm_id != expected_farm or not allowed_on_server_farm(
                actor, Permission.RECOMMENDATION_REQUEST, farm_id
            ):
                raise HTTPException(404, "agriai_field_not_found")
    except HTTPException:
        raise
    except Exception as exc:
        raise platform_runtime._db_unavailable("التحقق من صلاحية محاكاة الحقل", exc) from exc
    return {
        "status": "authorized",
        "tenant_id": str(actor.tenant_id),
        "user_id": str(actor.user_id),
        "farm_id": farm_id,
        "field_id": field_id,
    }
