"""توصيات الحقول، وإثبات سياقها الزراعي، وتسجيل نتائجها للتعلّم."""

from __future__ import annotations

import json
import logging
import math
from datetime import UTC, datetime
from pathlib import Path
from typing import Annotated

import validate_observations
from core.api_adapter import ApiRequest, handle_recommendation_request
from core.authorization import Permission
from core.canonical_schemas import UserSchema
from core.outcome_reconciler import (
    authoritative_outcome_label_refusal,
    recommendation_outcome_write_action,
)
from fastapi import APIRouter, Depends, HTTPException
from fastapi.responses import JSONResponse

from api.api_models import OutcomeRecordRequest, RecommendationRequest, refuse_unbound_advice
from api.command_store import CommandStore
from api.connection_lease import TenantConnectionLease
from api.decision_service_client import (
    record_recommendation_outcome as _mirror_recommendation_outcome_to_service,
)
from api.decision_sor_mode import (
    assert_platform_may_write_decision_sor,
    get_platform_decision_sor_mode,
)
from api.farm_scope import (
    ON_VISIBLE_RECOMMENDATION,
    on_the_fields_farm,
    refuse_ungranted_recommendation_outcome,
)
from api.field_context import _resolve_recommendation_policy
from api.field_models import FieldRecommendationRequest
from api.harvest_models import attach_yield_forecast
from api.idempotency import _idem_key, _idempotent, model_digest
from api.learning_feedback import (
    check_prior_outcome,
    lock_existing_outcome,
    require_outcome_farm,
)
from api.learning_feedback import server_outcome_labels as _server_outcome_labels
from api.platform_runtime import (
    _db_unavailable,
    _emit_domain_event,
    get_pool,
    require_permission,
    tenant_connection,
)
from api.recommendations_hub import jsonb_text as _jsonb
from api.recommendations_hub import (
    recommendation_issued_at,
    with_persisted_flag,
)
from api.recommendations_hub import (
    record_canonical_context as _record_canonical_context,
)

router = APIRouter()
logger = logging.getLogger("sahool.recommendations")


def _numeric_indicator_map(raw: dict | None) -> dict:
    """The indicator map contract: ``Mapping[str, float]``, enforced at the edge.

    ``bool`` is rejected explicitly — it is an ``int`` subclass, so a bare
    ``isinstance(v, (int, float))`` would admit ``True`` as the number 1 and let a
    flag masquerade as a measurement.
    """
    values = dict(raw or {})
    offenders = sorted(
        key
        for key, value in values.items()
        if value is not None
        and (
            isinstance(value, bool)
            or not isinstance(value, (int, float))
            or (isinstance(value, int) and value.bit_length() > 1023)
            or not math.isfinite(value)
        )
    )
    if offenders:
        raise HTTPException(
            status_code=422,
            detail=(f"current_indicators يجب أن تكون خريطة أرقام فقط — قيم غير رقميّة: {offenders}"),
        )
    return values


async def _persist_recommendation_on_connection(
    conn, user: UserSchema, req: RecommendationRequest, enriched: dict
) -> bool:
    """Persist the recommendation and its outbox event when a rec_id exists."""
    rec_id = enriched.get("rec_id")
    if not rec_id:
        return False
    await conn.execute(
        """INSERT INTO recommendations
            (rec_id, tenant_id, farm_id, field_id, crop, delivered,
             reason_ar, recommendation, cross_reference, provenance, issued_at)
           VALUES ($1, $2::uuid, $3, $4, $5, $6, $7,
                   $8::jsonb, $9::jsonb, $10::jsonb, $11::timestamptz)""",
        rec_id,
        str(user.tenant_id),
        getattr(req, "farm_id", None),
        getattr(req, "field_id", None),
        getattr(req, "crop", None),
        bool(enriched.get("delivered")),
        enriched.get("reason_ar"),
        _jsonb(enriched.get("base_recommendation")),
        _jsonb(enriched.get("cross_reference")),
        _jsonb(enriched.get("provenance")),
        recommendation_issued_at(enriched.get("timestamp")),
    )
    recorded = await _emit_domain_event(
        conn,
        user,
        "RECOMMENDATION_CREATED",
        "recommendation",
        rec_id,
        {
            "delivered": bool(enriched.get("delivered")),
            "field_id": getattr(req, "field_id", None),
            "crop": getattr(req, "crop", None),
        },
        critical=True,
    )
    if not recorded:
        raise RuntimeError("recommendation_event_not_stored")
    return True


async def _persist_recommendation(
    user: UserSchema, req: RecommendationRequest, enriched: dict, *, conn=None
) -> bool:
    """Store the recommendation and outbox event, reusing ``conn`` when supplied.

    The optional connection lets callers bind persisted Source-of-Truth reads and
    the recommendation write to one tenant-scoped transaction/snapshot. Failures
    remain best-effort and do not break the already-computed HTTP response, but they
    are no longer silent: the return value says whether the row was written, and the
    endpoints report it as ``persisted`` so a 200 never implies a stored record.
    """
    if not enriched.get("rec_id"):
        return False
    try:
        if conn is not None:
            # A savepoint keeps a failed INSERT from aborting the caller's transaction.
            async with conn.transaction():
                return await _persist_recommendation_on_connection(conn, user, req, enriched)
        async with tenant_connection(user) as owned_conn:
            return await _persist_recommendation_on_connection(owned_conn, user, req, enriched)
    except Exception:  # noqa: BLE001 — تدقيق أفضل-جهد لا يكسر المسار الحرج
        logger.warning("recommendation persist/audit failed (best-effort)", exc_info=True)
        return False


from core.recommendation_bridge import (  # noqa: E402 — F7, re-exported for callers
    RUNTIME_REFUSAL_STATUS as RUNTIME_REFUSAL_STATUS,
)
from core.recommendation_bridge import (  # noqa: E402
    CanonicalStateNotPassedToEngine,
    _runtime_engine,
    _runtime_failure_outcome,
    _runtime_pipeline_outcome,
    _runtime_refusal_outcome,
    _runtime_state_block,
)


async def _run_guarded_runtime_pipeline(user, req, api_req) -> JSONResponse | None:
    """Flag OFF keeps the legacy path; flag ON must never bypass canonical authority.

    The owner-composed state must qualify for proposals before invoking the guarded
    pipeline. Only supported water assessments may return a read-only preview;
    I/O or runtime failures are explicit 503 and never fall through to the legacy engine.
    """
    from shared.ai.recommendation_runtime.flags import ENABLE_RUNTIME_PIPELINE_CONSUMER

    if not ENABLE_RUNTIME_PIPELINE_CONSUMER:
        return None

    canonical = None
    try:
        if not req.field_id.strip():
            status_code, payload = _runtime_state_block(
                None, tenant_id=user.tenant_id, field_id=req.field_id
            )
            return JSONResponse(status_code=status_code, content=payload)
        from api.recommendation_evidence import prepare_guarded_assessment
        from api.routers.internal_service import _compose_canonical
        from shared.ai.recommendation_runtime.recommendation_runtime_pipeline import (
            RecommendationRuntimePipeline,
        )

        async with TenantConnectionLease(lambda: tenant_connection(user)) as conn:
            canonical = await _compose_canonical(
                conn, tenant_id=user.tenant_id, field_id=req.field_id
            )
            blocked = _runtime_state_block(
                canonical, tenant_id=user.tenant_id, field_id=req.field_id
            )
            if blocked is not None:
                status_code, payload = blocked
                return JSONResponse(status_code=status_code, content=payload)
            assessment = await prepare_guarded_assessment(
                conn, user, req, api_req, canonical, now=datetime.now(UTC)
            )
            result = await RecommendationRuntimePipeline().execute(
                tenant_id=user.tenant_id,
                field_id=req.field_id,
                context={"canonical_field_state": canonical, "signals": {}, "tool_outputs": {}},
                recommendation_engine=_runtime_engine(req, api_req, assessment=assessment),
                preview_only=True,
                intent="general",
            )
            status_code, payload = _runtime_pipeline_outcome(result)
            return JSONResponse(
                status_code=status_code, content=json.loads(json.dumps(payload, default=str))
            )
    except CanonicalStateNotPassedToEngine:
        status_code, payload = _runtime_refusal_outcome()
        return JSONResponse(status_code=status_code, content=payload)
    except Exception as exc:  # noqa: BLE001 — fail closed when guarded runtime was requested
        logger.warning("guarded runtime pipeline failed; refusing legacy fallback", exc_info=True)
        status_code, payload = _runtime_failure_outcome(None if canonical else exc)
        return JSONResponse(status_code=status_code, content=payload)


@router.post("/api/v1/recommendations")
async def recommendations(
    req: RecommendationRequest,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_REQUEST)),
    idem: Annotated[str | None, Depends(_idem_key)] = None,
):
    """The legacy validation field is accepted for compatibility, never trusted."""
    if req.tenant_id != user.tenant_id:
        raise HTTPException(status_code=403, detail="Cross-tenant recommendation request forbidden")
    return await _issue_recommendation(user, await on_the_fields_farm(user, req), idem, direct=True)


@router.post("/api/v1/recommendations/for-field")
async def recommendations_for_field(
    req: FieldRecommendationRequest,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_REQUEST)),
    idem: Annotated[str | None, Depends(_idem_key)] = None,
):
    """بناء شهادة الجودة من سجلات الحقل والموسم ضمن نطاق المستأجر."""
    return await _issue_recommendation(
        user, await on_the_fields_farm(user, req), idem, direct=False
    )


async def _issue_recommendation(user, req, idem, *, direct):
    from api import platform_runtime
    from api.persisted_canonical_repositories import load_agronomic_context
    from api.recommendation_context_loader import read_field_inputs
    from api.recommendation_evidence import confirmed_stage, read_evidence

    path = "/api/v1/recommendations" + ("" if direct else "/for-field")
    numeric_indicators = _numeric_indicator_map(req.current_indicators)
    api_req = ApiRequest(
        user=user,
        path=path,
        payload={
            "tenant_id": user.tenant_id,
            "farm_id": req.farm_id,
            "field_id": req.field_id,
            "crop": req.crop,
            "current_indicators": numeric_indicators,
            "district_id": req.district_id,
        },
    )
    runtime_outcome = await _run_guarded_runtime_pipeline(user, req, api_req)
    if runtime_outcome is not None:
        return runtime_outcome

    async def decide(conn, inputs):
        now = datetime.now(UTC)
        if inputs is None:
            # An owner may ask about an unregistered field (ADR-0053). No inherited evidence.
            validation = validate_observations.validate(Path(str(user.tenant_id)))
            canonical_context = {
                "season_id": None,
                "candidates": [],
                "limitations": ["CANONICAL_CONTEXT_UNAVAILABLE"],
            }
        else:
            stored = await load_agronomic_context(conn, field_id=req.field_id)
            validation, canonical_context = await read_evidence(
                conn,
                inputs,
                stored,
                req.crop,
                now,
                indicators=numeric_indicators,
                district_id=req.district_id,
            )
        api_req.payload["validation"] = validation
        api_req.payload["growth_stage"] = confirmed_stage(canonical_context)
        resp = handle_recommendation_request(api_req)
        enriched = getattr(resp, "enriched", None)
        if not enriched:
            if idem:
                raise HTTPException(resp.status_code if resp.status_code >= 400 else 503, resp.body)
            return {"code": resp.status_code, "body": resp.body}
        _record_canonical_context(enriched, canonical_context)
        if isinstance(enriched.get("base_recommendation"), dict):
            enriched["base_recommendation"]["requires_review"] = True
        if isinstance(resp.body.get("recommendation"), dict):
            resp.body["recommendation"]["requires_review"] = True
        season = canonical_context["season_id"]
        if season and enriched.get("delivered"):
            await attach_yield_forecast(conn, user, req, enriched, season)
        persisted = await _persist_recommendation(user, req, enriched, conn=conn)
        if idem and not persisted:
            raise HTTPException(503, "recommendation_not_stored")
        content = with_persisted_flag(resp.body, persisted)
        if inputs is not None:
            content["requires_review"] = True
            content["snapshot_id"] = canonical_context["snapshot_id"]
            content["eligibility_id"] = canonical_context["eligibility_id"]
            content["evidence_status"] = {
                "unavailable": canonical_context["limitations"],
                "missing": validation.get("missing_supported", []),
                "unsupported": canonical_context["unsupported_observables"],
                "blocking": validation.get("blocking_observables", []),
            }
        if persisted and season:
            content["season_id"] = season
            if enriched.get("delivered") and "yield_forecast" in (
                enriched.get("base_recommendation") or {}
            ):
                content["recommendation"] = enriched["base_recommendation"]
        return {"code": resp.status_code, "body": content}

    if platform_runtime._DB_POOL is None:
        if idem:
            raise HTTPException(503, "recommendation_store_required")
        result = await decide(None, None)
    else:
        async with tenant_connection(user) as conn:
            try:
                inputs = await read_field_inputs(
                    conn, user, req.field_id, permission=Permission.RECOMMENDATION_REQUEST
                )
            except HTTPException as exc:
                if (
                    idem
                    or exc.status_code != 404
                    or getattr(user.role, "value", user.role) != "owner"
                ):
                    raise
                inputs = None
            if inputs and inputs.scope.farm_id and inputs.scope.farm_id != req.farm_id:
                raise HTTPException(409, "field_context_changed")
            if idem:
                actor = str(user.user_id)
                scope = inputs.scope

                from api.decision_access import issuance_replay

                checked_replay = issuance_replay(conn, user, req, scope)
                result = await _idempotent(
                    CommandStore(get_pool(), conn=conn),
                    idem,
                    lambda: decide(conn, inputs),
                    command_type="recommendation.issue.direct"
                    if direct
                    else "recommendation.issue.for_field",
                    actor_id=actor,
                    tenant_id=str(user.tenant_id),
                    payload={"field_id": req.field_id},
                    present_replay=checked_replay,
                    request_digest=model_digest(
                        req,
                        scope={
                            "actor": actor,
                            "season": scope.season_id,
                            "material": scope.material_digest,
                            "policy": scope.policy_digest,
                        },
                    ),
                )
            else:
                result = await decide(conn, inputs)
    return JSONResponse(status_code=result["code"], content=result["body"])


@router.get("/api/v1/recommendations/engines")
async def recommendation_engines(
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_VIEW)),
):
    """كتالوج محرّكات التوصيات + السياسة الفعليّة لهذا المستأجِر (استبطان).

    يُرجع: الكتالوج الكامل (list_engines)، السياسة الخام من settings (أو null)،
    والمُعرّفات الفعليّة التي ستعمل لهذا المستأجِر (effective_enabled). السياسة
    تُضبَط عبر النقطة الموجودة لا نقطة كتابة جديدة:
        PUT /api/v1/settings  مع scope='platform', key='recommendation_engines',
        value مثل {"disabled": ["yield"]}.
    """
    import json as _json

    from api.recommendations_hub import list_engines

    engines = list_engines()
    policy_value = None
    enabled_ids: set[str] | None = None
    try:
        async with tenant_connection(user) as conn:
            row = await conn.fetchrow(
                "SELECT value FROM settings WHERE scope = 'platform' "
                "AND key = 'recommendation_engines'"
            )
        if row is not None:
            policy_value = row["value"]
            if isinstance(policy_value, str):
                policy_value = _json.loads(policy_value)
            enabled_ids = await _resolve_recommendation_policy(policy_value)
    except Exception:  # noqa: BLE001 — best-effort: تعذّر القراءة ⇒ افتراضيّ (null)
        logging.exception("recommendation engines: policy read failed")
        policy_value = None
        enabled_ids = None

    # المُعرّفات الفعليّة: عند غياب سياسة (None) ⇒ كلّ محرّك بـ default_enabled=True.
    if enabled_ids is None:
        effective = [e["id"] for e in engines if e["default_enabled"]]
    else:
        effective = [e["id"] for e in engines if e["id"] in enabled_ids]
    return {
        "engines": engines,
        "policy": policy_value,
        "effective_enabled": effective,
    }


@router.post("/api/v1/recommendations/economic-adaptation")
def economic_adaptation_endpoint(
    crop_options: list[dict],
    area_ha: float | None = None,
    annual_revenue_usd: float | None = None,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_REQUEST)),
):
    """يكيّف خيارات المحاصيل حسب القدرة الاقتصاديّة (اقتراح متدرّج لا فرض).

    متّسق مع استقلاليّة المزارع: كلّ الخيارات تبقى مرئيّة، الترتيب اقتراح.
    """
    from core.economic_adaptation import adapt_recommendation

    return adapt_recommendation(
        crop_options, area_ha=area_ha, annual_revenue_usd=annual_revenue_usd
    )


@router.get("/api/v1/recommendations/capacity-profiles")
def capacity_profiles_endpoint():
    """ملفّات طبقات القدرة الاقتصاديّة (مرجع شفّاف)."""
    from core.economic_adaptation import get_capacity_profiles

    return get_capacity_profiles()


@router.post("/api/v1/recommendations/candidates")
def generate_crop_candidates(
    candidates: list[dict],
    goal: str = "max_profit",
    top_n: int = 3,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_REQUEST)),
):
    """يولّد بدائل زراعيّة مُقيَّمة حسب هدف المزارع — كلّ الخيارات مرئيّة (الوكالة).

    candidates: قائمة خيارات، كلّ منها dict بصفات موثّقة (crop_id, name_ar, is_suited,
    water_need_level, upfront_cost_level, profit_potential_level, is_staple, drought_score)
    — تُملأ من محرّكات سهول (الملاءمة/الماء/الاقتصاد/تحمّل الجفاف). تقييم حتميّ شفّاف.
    goal ∈ {max_profit, food_security, min_water, drought_resilience}.
    """
    from core.engines.candidate_generator import (
        CropCandidate,
        FarmerGoal,
        generate_candidates,
    )

    try:
        g = FarmerGoal(goal)
    except ValueError as e:
        raise HTTPException(status_code=422, detail=f"هدف غير معروف: {goal}") from e
    if not isinstance(top_n, int) or top_n < 1:
        raise HTTPException(status_code=422, detail="top_n يجب أن يكون عدداً صحيحاً موجباً")

    def _req_bool(c: dict, key: str) -> bool:
        # JSON يجب أن يكون true/false صريحاً (لا "false" نصّاً تصبح True بصمت)
        v = c.get(key, False)
        if not isinstance(v, bool):
            raise HTTPException(status_code=422, detail=f"{key} يجب أن يكون true/false")
        return v

    def _req_score(c: dict):
        v = c.get("drought_score")
        if v is None:
            return None
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            raise HTTPException(status_code=422, detail="drought_score يجب أن يكون رقماً [0,1]")
        v = float(v)
        if not 0.0 <= v <= 1.0:
            raise HTTPException(status_code=422, detail="drought_score خارج المدى [0,1]")
        return v

    objs: list = []
    for c in candidates:
        if not isinstance(c, dict) or "crop_id" not in c:
            raise HTTPException(status_code=422, detail="كلّ خيار يجب أن يكون كائناً فيه crop_id")
        objs.append(
            CropCandidate(
                crop_id=str(c["crop_id"]),
                name_ar=str(c.get("name_ar", c["crop_id"])),
                is_suited=_req_bool(c, "is_suited"),
                water_need_level=str(c.get("water_need_level", "mid")),
                upfront_cost_level=str(c.get("upfront_cost_level", "mid")),
                profit_potential_level=str(c.get("profit_potential_level", "unknown")),
                is_staple=_req_bool(c, "is_staple"),
                drought_score=_req_score(c),
            )
        )

    return generate_candidates(objs, g, top_n=top_n)


async def _cutover_outcome_labels(user, req: OutcomeRecordRequest) -> dict:
    """S4 cutover: reconcile labels against the sealed recommendation before the only write.

    The platform is read-only evidence until decision-service owns that projection: one
    tenant read, no platform write. A contradicting prediction/maturity is 422 exactly as
    pre-cutover; an unverified label never becomes authoritative learning truth; evidence
    unavailable ⇒ 503 and no write, never a fall back to client labels.
    """
    try:
        async with tenant_connection(user) as conn:
            await refuse_ungranted_recommendation_outcome(conn, user, req)
            labels = await _server_outcome_labels(conn, req)
    except HTTPException:
        raise
    except Exception as exc:  # noqa: BLE001
        raise _db_unavailable("مصالحة تسميات النتيجة قبل القطع", exc) from exc
    if refusal := authoritative_outcome_label_refusal(labels):
        raise HTTPException(status_code=422, detail=refusal)
    return labels


@router.post("/api/v1/recommendations/outcomes", status_code=201)
async def record_recommendation_outcome(
    req: OutcomeRecordRequest,
    idem: str | None = Depends(_idem_key),
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_REQUEST)),
):
    """Record with one authoritative writer. Cutover requires its durable outcome_id."""
    await refuse_unbound_advice(req)
    if req.matured_within_lag and req.actual_yield_t_ha is None:
        raise HTTPException(
            status_code=422,
            detail="matured_within_lag=true يستلزم actual_yield_t_ha (نتيجة فعليّة)",
        )

    service_payload = {
        "recommendation_id": req.recommendation_id,
        "field_id": req.field_id,
        "season_id": req.season_id,
        "outcome": "actual_recorded" if req.actual_yield_t_ha is not None else "pending",
        "idempotency_key": idem,
        "metadata": {
            "farm_id": req.farm_id,
            "crop": req.crop,
            "predicted_yield_t_ha": req.predicted_yield_t_ha,
            "actual_yield_t_ha": req.actual_yield_t_ha,
            "accepted": req.accepted,
            "matured_within_lag": req.matured_within_lag,
        },
    }
    mode = get_platform_decision_sor_mode()

    if mode.strict_decision_service_required:
        # S4: decision-service is the sole WRITER. Labels are reconciled (read only) first.
        labels = await _cutover_outcome_labels(user, req)
        service_payload["metadata"].update(labels)
        service_payload["season_id"] = labels["season_id"]
        service_result = await _mirror_recommendation_outcome_to_service(
            service_payload,
            tenant_id=str(user.tenant_id),
        )
        if not service_result.get("authoritative") or not service_result.get("persisted"):
            raise HTTPException(
                status_code=503,
                detail="decision-service لم يثبت الكتابة السلطوية؛ رفض القطع الجزئي",
            )
        outcome_id = service_result.get("outcome_id")
        if outcome_id is None:
            raise HTTPException(
                status_code=503,
                detail="decision-service لم يُعد هوية outcome_id المتوافقة",
            )
        return {
            "outcome_id": outcome_id,
            "recorded": True,
            "replayed": bool(service_result.get("replayed", False)),
            "authoritative_store": "decision-service",
        }

    # Pre-cutover bridge: platform is the only authoritative writer.
    try:
        async with tenant_connection(user) as conn:
            await refuse_ungranted_recommendation_outcome(conn, user, req)

            async def _work():
                return await _record_platform_outcome(conn, req, user, service_payload)

            async def _present(cached):
                await require_outcome_farm(conn, user, req.field_id, cached.get("farm_id"))
                return cached

            if idem:
                result = await _idempotent(
                    CommandStore(get_pool(), conn=conn),
                    idem,
                    _work,
                    command_type="recommendation.outcome.record",
                    present_replay=_present,
                    actor_id=str(user.user_id),
                    tenant_id=str(user.tenant_id),
                    payload={"field_id": req.field_id, "crop": req.crop},
                    request_digest=model_digest(req),
                )
            else:
                result = await _work()
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise _db_unavailable("تسجيل نتيجة التوصية", e) from e

    # A cached command skipped the verified write. Never mirror the raw request on replay.
    result["authoritative_store"] = "sahool-platform"
    result.setdefault("replayed", False)
    if req.recommendation_id is None or "prediction_source" not in service_payload["metadata"]:
        return result
    try:
        await _mirror_recommendation_outcome_to_service(
            service_payload,
            tenant_id=str(user.tenant_id),
        )
    except Exception:  # noqa: BLE001 — pre-cutover mirror is fail-soft by contract
        logger.warning("recommendation outcome mirror failed", exc_info=True)

    return result


async def _record_platform_outcome(
    conn, req, user, service_payload=None, *, measured_at: str | None = None
) -> dict:
    """Write under the caller's tenant transaction, including measured-harvest reconciliation."""
    assert_platform_may_write_decision_sor("recommendation_outcomes")
    tenant = str(user.tenant_id)
    existing = await lock_existing_outcome(conn, tenant, req)
    prior = existing["season_id"] if existing and req.season_id is None else None
    labels = (
        await _server_outcome_labels(conn, req)
        if measured_at is None and prior is None
        else await _server_outcome_labels(conn, req, measured_at=measured_at, legacy_season=prior)
    )
    action = recommendation_outcome_write_action(existing, actual_yield_t_ha=req.actual_yield_t_ha)
    if existing:
        if measured_at is None and existing["match_count"] == 1:
            await require_outcome_farm(conn, user, req.field_id, existing["farm_id"])
        labels = check_prior_outcome(existing, req, labels, action, harvest=measured_at is not None)
    if service_payload is not None and (not existing or existing["match_count"] == 1):
        service_payload["metadata"].update(labels)
        service_payload["season_id"] = labels["season_id"]
        if existing and "accepted" not in req.model_fields_set:
            service_payload["metadata"]["accepted"] = existing["accepted"]
    pred, matured = labels["predicted_yield_t_ha"], labels["matured_within_lag"]
    farm, season = labels["farm_id"], labels["season_id"]
    result = {"recorded": True, **labels}
    if action == "conflict":
        raise HTTPException(status_code=409, detail="outcome_already_recorded")
    if action == "replay":
        outcome_id = existing["outcome_id"]
        # A matching actual can safely repair an unbound legacy row. A pending
        # replay may enrich a pending row, never a completed one without its actual.
        if (
            existing["season_id"] is None
            and existing["match_count"] == 1
            and season is not None
            and (existing["actual_yield_t_ha"] is None or req.actual_yield_t_ha is not None)
        ):
            await conn.execute(
                """UPDATE recommendation_outcomes
                   SET season_id=$2, farm_id=COALESCE(farm_id,$3)
                   WHERE outcome_id=$1 AND tenant_id=$4::uuid AND season_id IS NULL""",
                outcome_id,
                season,
                farm,
                tenant,
            )
            return {**result, "outcome_id": outcome_id, "season_repaired": True}
        return {
            **result,
            "outcome_id": outcome_id,
            "season_id": existing["season_id"],
            "replayed": True,
        }
    if action == "complete":
        await conn.execute(
            """UPDATE recommendation_outcomes
               SET actual_yield_t_ha=$2, predicted_yield_t_ha=$3,
                   accepted=COALESCE($4::boolean, accepted), matured_within_lag=$5,
                   outcome_recorded_at=now(), season_id=$6,
                   farm_id=COALESCE(farm_id,$7)
               WHERE outcome_id=$1 AND tenant_id=$8::uuid""",
            existing["outcome_id"],
            req.actual_yield_t_ha,
            pred,
            req.accepted if "accepted" in req.model_fields_set else None,
            matured,
            season,
            farm,
            tenant,
        )
        return {**result, "outcome_id": existing["outcome_id"], "completed_pending": True}
    row = await conn.fetchrow(
        """INSERT INTO recommendation_outcomes
               (tenant_id, field_id, farm_id, season_id, crop, recommendation_id,
                predicted_yield_t_ha, actual_yield_t_ha, accepted, matured_within_lag,
                outcome_recorded_at)
           VALUES ($1::uuid, $2, $3, $4, $5, $6, $7, $8, $9, $10,
                   CASE WHEN $8::numeric IS NOT NULL THEN now() ELSE NULL END)
           RETURNING outcome_id""",
        tenant,
        req.field_id,
        farm,
        season,
        req.crop,
        req.recommendation_id,
        pred,
        req.actual_yield_t_ha,
        req.accepted,
        matured,
    )
    return {**result, "outcome_id": row["outcome_id"]}


# مُسجَّل أخيراً عمداً: مسار البارامتر {rec_id} يجب ألّا يسبق المسارات الساكنة
# (/engines /capacity-profiles …) وإلّا التقطها — FastAPI يطابق بترتيب التسجيل.
@router.get("/api/v1/recommendations/{rec_id}")
async def get_recommendation(
    rec_id: str,
    user: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_REQUEST)),
):
    """جلب توصية مُخزَّنة + شرحها الكامل بـrec_id (C2 — الشرح متتبَّع).

    معزول بالمستأجِر عبر RLS (tenant_connection). يُعيد الأحدث إن تكرّر rec_id."""

    def _jb(v):
        return json.loads(v) if isinstance(v, str) else (v or {})

    async with tenant_connection(user) as conn:
        row = await conn.fetchrow(
            f"""SELECT rec_id, farm_id, field_id, crop, delivered, reason_ar,
                      recommendation, cross_reference, provenance, issued_at, created_at,
                      provenance #>> '{{input_snapshot,canonical_agronomic_context,season_id}}'
                          AS issued_season_id
               FROM recommendations
               WHERE rec_id = $1 AND {ON_VISIBLE_RECOMMENDATION}
               ORDER BY created_at DESC
               LIMIT 1""",
            rec_id,
        )
        if row:
            await require_outcome_farm(conn, user, row["field_id"], row["farm_id"], reading=True)
    if row is None:
        raise HTTPException(status_code=404, detail="recommendation not found")
    return {
        "rec_id": row["rec_id"],
        "farm_id": row["farm_id"],
        "season_id": row["issued_season_id"],
        "field_id": row["field_id"],
        "crop": row["crop"],
        "delivered": row["delivered"],
        "reason_ar": row["reason_ar"],
        "recommendation": _jb(row["recommendation"]),
        # الشرح (forensic): نسخ النماذج + مصدر الطقس + لقطة المدخلات + حالات مشابهة.
        "explanation": {
            "provenance": _jb(row["provenance"]),
            "cross_reference": _jb(row["cross_reference"]),
        },
        "issued_at": row["issued_at"].isoformat() if row["issued_at"] else None,
        "created_at": row["created_at"].isoformat() if row["created_at"] else None,
    }
