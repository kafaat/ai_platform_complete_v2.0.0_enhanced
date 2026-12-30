"""Optional persistent runtime store for Phase 9-12 facades.

The Phase 9-12 shared modules stay deterministic and dependency-light. This
adapter is the thin runtime activation layer: if the FastAPI app exposes
``app.state.db_pool`` it persists outputs into the Phase migration tables; if no
pool is available it returns a truthful ``persisted=False`` marker without
breaking local contract tests.
"""

from __future__ import annotations

import json
import logging
import os
from datetime import UTC, datetime
from importlib import import_module
from typing import Any
from uuid import UUID

from fastapi import HTTPException, Request

from shared.owner_calls import platform_caller

model_commands = import_module("services.agriai-engine.model_commands")
evidence_commands = import_module("services.raster-service.evidence_commands")
feature_candidates = import_module("services.field-management-service.feature_candidates")

logger = logging.getLogger(__name__)


def _persistence_required(request: Request | None = None) -> bool:
    values = {
        os.getenv("PHASE_RUNTIME_PERSISTENCE_REQUIRED", ""),
        os.getenv("SAHOOL_ENV", ""),
        os.getenv("APP_ENV", ""),
        os.getenv("ENVIRONMENT", ""),
    }
    if request is not None:
        try:
            values.add(str(getattr(request.app.state, "phase_runtime_persistence_required", "")))
        except Exception:  # noqa: BLE001 — قراءة علم اختياريّ من app.state؛ غيابه يُتجاهَل بأمان
            pass
    normalized = {str(v).strip().lower() for v in values if v is not None}
    return bool(normalized & {"1", "true", "yes", "required", "production", "prod", "staging"})


def _missing_runtime_dependency(
    request: Request, reason: str, *, status_code: int = 503
) -> dict[str, Any]:
    if _persistence_required(request):
        raise HTTPException(
            status_code=status_code,
            detail={
                "error": "phase_runtime_persistence_required",
                "reason": reason,
                "hint": "Configure app.state.db_pool and X-Tenant-Id/app.current_tenant for Phase 9-12 runtime writes.",
            },
        )
    return {"persisted": False, "reason": reason}


def _tenant_required(
    request: Request, tenant: UUID | None, reason: str = "x_tenant_id_missing"
) -> dict[str, Any] | None:
    if tenant is None and _persistence_required(request):
        raise HTTPException(
            status_code=400,
            detail={
                "error": "phase_runtime_tenant_required",
                "reason": reason,
                "hint": "Send X-Tenant-Id and ensure the DB session sets app.current_tenant before RLS-protected writes.",
            },
        )
    return None


def tenant_id_from_request(request: Request, fallback: str | None = None) -> str | None:
    return request.headers.get("x-tenant-id") or request.headers.get("X-Tenant-Id") or fallback


def _pool(request: Request):
    return getattr(request.app.state, "db_pool", None)


def _uuid(value: Any) -> UUID | None:
    if value in (None, "", "None"):
        return None
    try:
        return UUID(str(value))
    except Exception:  # noqa: BLE001 — تحويل UUID اختياريّ؛ قيمة غير صالحة ⇒ None بأمان
        return None


def _json(value: Any) -> str:
    return json.dumps(value if value is not None else {}, ensure_ascii=False, default=str)


async def _set_rls_tenant(conn: Any, tenant: UUID | None) -> None:
    """Bind PostgreSQL RLS context when tenant is known.

    The Phase 9-12 migrations now accept app.current_tenant as canonical
    while preserving app.tenant_id compatibility. Both are set transaction-locally, so
    every caller holds a transaction (``conn.transaction()``);
    outside one the setting is lost before the next statement.
    """
    if tenant is not None:
        await conn.execute("SELECT set_config('app.current_tenant', $1, true)", str(tenant))
        await conn.execute("SELECT set_config('app.tenant_id', $1, true)", str(tenant))


def _unproven_learning_update_fields(result: dict, tenant: str, sent: dict) -> list[str]:
    """What the service's success reply does not prove about the learning update it stored.

    ``authoritative``/``persisted`` alone are not enough. Before W2-03 the service inserted
    with ``ON CONFLICT DO NOTHING`` and had no review columns: a reused id reported success while
    nothing changed, and an approved or rejected review was dropped. The cutover stays
    fail-closed: the reply must echo the tenant, the id, the write outcome and the review verdict
    read back from the stored row. ``unchanged`` is an exact resend whose stored row equals what
    was sent, so with a matching review it proves persistence as well as a write does.
    """
    unproven: list[str] = []
    if str(result.get("tenant_id") or "") != str(tenant):
        unproven.append("tenant_id")
    if str(result.get("update_id") or "") != str(sent.get("update_id") or ""):
        unproven.append("update_id")
    if result.get("write") not in {"inserted", "updated", "unchanged"}:
        unproven.append("write")
    for key in ("review_status", "agronomically_approved"):
        if key not in result or result.get(key) != sent.get(key):
            unproven.append(key)
    return unproven


def _timestamp(value: Any, field: str, *, optional: bool = False) -> datetime | None:
    """Bind a real aware datetime to asyncpg; never guess a missing timezone.

    A SQL ``::timestamptz`` cast does not make asyncpg accept an ISO string: its
    binary encoder needs a datetime before PostgreSQL evaluates that cast.
    Optional missing event times retain the existing SQL ``now()`` fallback.
    """
    if value is None and optional:
        return None
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.replace("Z", "+00:00"))
        except (ValueError, OverflowError):
            value = None
    if isinstance(value, datetime) and value.tzinfo is not None:
        try:
            if value.utcoffset() is not None:
                return value.astimezone(UTC)
        except (ValueError, OverflowError):
            pass
    raise HTTPException(
        status_code=422,
        detail={
            "code": "invalid_phase_timestamp",
            "field": field,
            "message": "An explicit timezone-aware timestamp is required.",
        },
    )


def _event_id(event: dict[str, Any]) -> str:
    return str(event.get("event_id") or f"evt_{hash(_json(event)) & 0xFFFFFFFF:x}")


async def persist_runtime_event(
    request: Request,
    *,
    tenant: UUID | None,
    field: UUID | None,
    aggregate_type: str,
    aggregate_id: str,
    event_type: str,
    payload: dict[str, Any],
    status: str = "pending",
) -> dict[str, Any]:
    pool = _pool(request)
    if pool is None:
        return _missing_runtime_dependency(request, "db_pool_missing")
    tenant_error = _tenant_required(request, tenant)
    if tenant_error is not None:
        return tenant_error
    event = {
        "aggregate_type": aggregate_type,
        "aggregate_id": aggregate_id,
        "event_type": event_type,
        "payload": payload,
    }
    async with pool.acquire() as conn, conn.transaction():
        await _set_rls_tenant(conn, tenant)
        await conn.execute(
            """
            INSERT INTO runtime_event_outbox
                (tenant_id, field_id, event_id, aggregate_type, aggregate_id, event_type, payload, status)
            VALUES ($1,$2,$3,$4,$5,$6,$7::jsonb,$8)
            ON CONFLICT (event_id) DO NOTHING
            """,
            tenant,
            field,
            _event_id(event),
            aggregate_type,
            aggregate_id,
            event_type,
            _json(payload),
            status,
        )
    return {"persisted": True, "event_type": event_type}


def phase9_tenant(request: Request, plan: dict[str, Any]) -> UUID | None:
    """Resolve a plan once, rejecting contradictory tenant claims before any write."""
    header = tenant_id_from_request(request)
    claimed = plan.get("tenant_id")
    tenant = _uuid(header or claimed)
    if header and claimed and (tenant is None or tenant != _uuid(claimed)):
        raise HTTPException(409, "phase9_tenant_mismatch")
    return tenant


async def persist_phase9_plan(request: Request, plan: dict[str, Any]) -> dict[str, Any]:
    pool = _pool(request)
    tenant = phase9_tenant(request, plan)
    field = _uuid(plan.get("field_id"))
    tenant_error = _tenant_required(request, tenant)
    if tenant_error is not None:
        return tenant_error
    if pool is None or field is None or tenant is None:
        return _missing_runtime_dependency(request, "db_pool_or_valid_tenant_field_missing")
    async with pool.acquire() as conn, conn.transaction():
        await _set_rls_tenant(conn, tenant)
        existing_id = await previous_plan(conn, tenant, field, plan)
        if existing_id:
            return {
                "persisted": True,
                "execution_plan_id": str(existing_id),
                "commands": len(plan["commands"]),
            }
        row = await conn.fetchrow(
            """
            INSERT INTO autonomous_execution_plan
                (tenant_id, field_id, recommendation_id, source_state_id, mode, status, safety_gate, verification_plan)
            VALUES ($1,$2,$3,$4,$5,$6,$7::jsonb,$8::jsonb)
            RETURNING id
            """,
            tenant,
            field,
            str(plan.get("recommendation_id")),
            str(plan.get("source_state_id")),
            str(plan.get("mode")),
            str(plan.get("status")),
            _json(plan.get("safety_gate")),
            _json(plan.get("verification_plan")),
        )
        plan_id = row["id"]
        for cmd in plan.get("commands") or []:
            await enqueue_command(conn, tenant, field, plan_id, cmd)
    return {
        "persisted": True,
        "execution_plan_id": str(plan_id),
        "commands": len(plan.get("commands") or []),
    }


async def persist_phase9_verification(
    request: Request,
    result: dict[str, Any],
    execution_plan: dict[str, Any],
    telemetry: dict[str, Any],
) -> dict[str, Any]:
    pool = _pool(request)
    field = _uuid(execution_plan.get("field_id"))
    tenant = phase9_tenant(request, execution_plan)
    tenant_error = _tenant_required(request, tenant)
    if tenant_error is not None:
        return tenant_error
    if pool is None or field is None:
        return _missing_runtime_dependency(request, "db_pool_or_valid_field_id_missing")
    async with pool.acquire() as conn, conn.transaction():
        await _set_rls_tenant(conn, tenant)
        await conn.execute(
            """
            INSERT INTO execution_verification_event
                (tenant_id, field_id, execution_id, recommendation_id, status, telemetry, field_response)
            VALUES ($1,$2,$3,$4,$5,$6::jsonb,$7::jsonb)
            """,
            tenant,
            field,
            str(execution_plan.get("execution_id")),
            str(execution_plan.get("recommendation_id")),
            str(result.get("status") or result.get("verification_status") or "verified"),
            _json(telemetry),
            _json(result),
        )
    return {"persisted": True}


async def persist_model_version(request: Request, model: dict[str, Any]) -> dict[str, Any]:
    pool = _pool(request)
    if pool is None:
        return _missing_runtime_dependency(request, "db_pool_missing")
    async with pool.acquire() as conn:
        await model_commands.register(conn, model)
    return {"persisted": True}


async def persist_feature_dataset(
    request: Request, spec: dict[str, Any], dataset: dict[str, Any]
) -> dict[str, Any]:
    pool = _pool(request)
    tenant = _uuid(tenant_id_from_request(request))
    tenant_error = _tenant_required(request, tenant)
    if tenant_error is not None:
        return tenant_error
    if pool is None or tenant is None:
        return _missing_runtime_dependency(request, "db_pool_or_x_tenant_id_missing")
    records = dataset.get("records", []) or []
    event_times = [
        _timestamp(rec.get("event_time"), f"records[{i}].event_time", optional=True)
        for i, rec in enumerate(records)
    ]
    async with pool.acquire() as conn, conn.transaction():
        await _set_rls_tenant(conn, tenant)
        await record_learning(conn, tenant, "spec", spec)
        await record_learning(conn, tenant, "dataset", dataset)
        for rec, event_time in zip(records, event_times, strict=True):
            entity_id = str(rec.get("entity_id"))
            await conn.execute(
                """
                INSERT INTO online_feature_values
                    (tenant_id, entity_type, entity_id, feature_set_id, event_time, values, labels, quality)
                VALUES ($1,$2,$3,$4,COALESCE($5::timestamptz, now()),$6::jsonb,$7::jsonb,$8::jsonb)
                ON CONFLICT (tenant_id, entity_type, entity_id, feature_set_id, event_time)
                DO UPDATE SET values = EXCLUDED.values, labels = EXCLUDED.labels, quality = EXCLUDED.quality
                """,
                tenant,
                str(rec.get("entity_type", dataset.get("entity_type", "field"))),
                entity_id,
                str(dataset.get("feature_set_id")),
                event_time,
                _json(rec.get("features")),
                _json(rec.get("labels")),
                _json(rec.get("quality")),
            )
    return {"persisted": True, "online_rows": len(dataset.get("records", []) or [])}


def phase9_feature_event_times(
    records: list[dict[str, Any]], *, tenant: UUID | None
) -> list[datetime | None]:
    """Validate the batch tenant and timestamps before even the plan is stored."""
    for rec in records:
        if tenant and rec.get("tenant_id") and _uuid(rec["tenant_id"]) != tenant:
            raise HTTPException(409, "feature_tenant_mismatch")
    return [
        _timestamp(rec.get("event_time"), f"records[{i}].event_time", optional=True)
        for i, rec in enumerate(records)
    ]


async def persist_phase9_feature_batch(
    request: Request, plan: dict[str, Any], records: list[dict[str, Any]]
) -> dict[str, Any]:
    pool = _pool(request)
    tenant = phase9_tenant(request, plan)
    tenant_error = _tenant_required(request, tenant)
    if tenant_error is not None:
        return tenant_error
    if pool is None or tenant is None:
        return _missing_runtime_dependency(request, "db_pool_or_tenant_missing")
    event_times = phase9_feature_event_times(records, tenant=tenant)
    async with pool.acquire() as conn, conn.transaction():
        await _set_rls_tenant(conn, tenant)
        for rec, event_time in zip(records, event_times, strict=True):
            await feature_candidates.store(conn, tenant=tenant, record=rec, event_time=event_time)
    return {"persisted": True, "features": len(records)}


async def persist_iot_dispatch_batch(
    request: Request, execution_plan: dict[str, Any], batch: dict[str, Any]
) -> dict[str, Any]:
    """Persist Phase 9 IoT dispatch attempts without requiring live hardware.

    The table is append-only by idempotency key/envelope to support replay,
    forensic review and worker pickup. Missing DB/pool returns a truthful
    non-persisted marker instead of pretending success.
    """
    pool = _pool(request)
    tenant = phase9_tenant(request, execution_plan)
    field = _uuid(execution_plan.get("field_id"))
    tenant_error = _tenant_required(request, tenant)
    if tenant_error is not None:
        return tenant_error
    if pool is None or tenant is None or field is None:
        return _missing_runtime_dependency(request, "db_pool_or_valid_tenant_field_missing")
    async with pool.acquire() as conn, conn.transaction():
        await _set_rls_tenant(conn, tenant)
        rows = await record_dispatches(conn, tenant, field, execution_plan, batch)
    return {
        "persisted": True,
        "rows": rows,
        "dispatch_batch_id": str(batch.get("dispatch_batch_id")),
    }


async def persist_phase10_learning_outputs(
    request: Request, outputs: dict[str, Any]
) -> dict[str, Any]:
    pool = _pool(request)
    tenant = _uuid(tenant_id_from_request(request))
    tenant_error = _tenant_required(request, tenant)
    if tenant_error is not None:
        return tenant_error
    if pool is None or tenant is None:
        return _missing_runtime_dependency(request, "db_pool_or_x_tenant_id_missing")
    feature_runtime = outputs.get("feature_store_runtime") or {}
    snapshot = feature_runtime.get("point_in_time_snapshot") or {}
    snapshot_as_of = (
        _timestamp(snapshot.get("as_of"), "point_in_time_snapshot.as_of")
        if snapshot.get("snapshot_id")
        else None
    )
    # One local cycle is one transaction, including the tenant settings. A late
    # failure must not leave earlier lifecycle, feature or model rows committed.
    async with pool.acquire() as conn, conn.transaction():
        await _set_rls_tenant(conn, tenant)
        promotion = outputs.get("model_promotion") or {}
        if promotion:
            await record_learning(conn, tenant, "decision", promotion)
        update = outputs.get("online_learning_update") or {}
        service_owns_learning_update = False
        if update:
            # جسر #2: نَسَب المصدر — كلّ تحديث تعلّم يُحَلّ مصدره وحالة قابليّة تتبّعه قبل
            # الكتابة. صدق: تحديث بلا مصدر ⇒ traceability_status='rejected_untraceable'.
            from core.learning_source_lineage import resolve_learning_source

            _lin = resolve_learning_source(update)
            from api.decision_service_client import (
                record_learning_update as _mirror_learning_update_to_service,
            )
            from api.decision_sor_mode import (
                assert_platform_may_write_decision_sor,
                get_platform_decision_sor_mode,
            )

            service_payload = {
                "update_id": str(update.get("update_id")),
                "model_id": str(update.get("model_id")),
                "feature_set_id": str(update.get("feature_set_id")),
                "learning_rate": float(update.get("learning_rate", 0.01)),
                "sample_count": int(update.get("sample_count", 0)),
                "label_summary": update.get("label_summary", {}),
                "drift_score": float(update.get("drift_score", 0)),
                "action": str(update.get("action")),
                "source_type": _lin["source_type"],
                "source_id": _lin["source_id"],
                "field_id": _lin["field_id"],
                "season_id": _lin["season_id"],
                "recommendation_id": _lin["recommendation_id"],
                "decision_id": _lin["decision_id"],
                "evidence_snapshot_id": _lin["evidence_snapshot_id"],
                "review_status": _lin["review_status"],
                "agronomically_approved": _lin["agronomically_approved"],
                "agronomic_review": _lin["review"],
            }
            # S5-EXEC-01 cutover: once decision-service is the SoR, the platform does not
            # write this table at all. Strict mode must get proof of authoritative
            # persistence from the service, or refuse the request. This remote
            # owner is outside the local PostgreSQL transaction: its acknowledged
            # write cannot be rolled back if a later local write fails. Exact
            # resends are verified by the service receipt; this is not a distributed
            # atomic commit and must never fall back to a local learning write.
            mode = get_platform_decision_sor_mode()
            if mode.strict_decision_service_required:
                service_result = await _mirror_learning_update_to_service(
                    service_payload, tenant_id=str(tenant)
                )
                if not service_result.get("authoritative") or not service_result.get("persisted"):
                    raise RuntimeError(
                        "decision-service did not prove authoritative learning-update persistence"
                    )
                unproven = _unproven_learning_update_fields(service_result, tenant, service_payload)
                if unproven:
                    raise RuntimeError(
                        "decision-service did not prove authoritative learning-update persistence"
                        f" of {', '.join(unproven)}"
                    )
                service_owns_learning_update = True
        if update and not service_owns_learning_update:
            assert_platform_may_write_decision_sor("online_learning_updates")
            await conn.execute(
                """
                INSERT INTO online_learning_updates
                    (tenant_id, update_id, model_id, feature_set_id, learning_rate, sample_count,
                     label_summary, drift_score, action, source_type, source_id, field_id, season_id,
                     recommendation_id, decision_id, evidence_snapshot_id, traceability_status,
                     review_status, agronomically_approved, agronomic_review)
                VALUES ($1,$2,$3,$4,$5,$6,$7::jsonb,$8,$9,$10,$11,$12,$13,$14,$15,$16,$17,$18,$19,$20::jsonb)
                ON CONFLICT (tenant_id, update_id) DO UPDATE SET
                    action = EXCLUDED.action, drift_score = EXCLUDED.drift_score,
                    source_type = EXCLUDED.source_type, source_id = EXCLUDED.source_id,
                    traceability_status = EXCLUDED.traceability_status,
                    review_status = EXCLUDED.review_status,
                    agronomically_approved = EXCLUDED.agronomically_approved,
                    agronomic_review = EXCLUDED.agronomic_review
                """,
                tenant,
                str(update.get("update_id")),
                str(update.get("model_id")),
                str(update.get("feature_set_id")),
                float(update.get("learning_rate", 0.01)),
                int(update.get("sample_count", 0)),
                _json(update.get("label_summary", {})),
                float(update.get("drift_score", 0)),
                str(update.get("action")),
                _lin["source_type"],
                _lin["source_id"],
                _lin["field_id"],
                _lin["season_id"],
                _lin["recommendation_id"],
                _lin["decision_id"],
                _lin["evidence_snapshot_id"],
                _lin["traceability_status"],
                _lin["review_status"],
                _lin["agronomically_approved"],
                _json(_lin["review"]) if _lin["review"] is not None else None,
            )
        scenario = outputs.get("scenario_result") or {}
        if scenario:
            await record_learning(
                conn, tenant, "scenario", {**scenario, "field_id": _uuid(scenario.get("field_id"))}
            )
        registry = feature_runtime.get("registry") or {}
        feature_set = registry.get("feature_set") or {}
        if feature_set:
            await record_learning(conn, tenant, "feature_set", feature_set)
        for definition in registry.get("definitions") or []:
            await conn.execute(
                """
                INSERT INTO feature_definitions_runtime
                    (tenant_id, feature_id, name, version, entity_type, value_type, owner, ttl_hours, sources, transformations, quality_gates)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb,$10::jsonb,$11::jsonb)
                ON CONFLICT (tenant_id, feature_id) DO UPDATE SET
                    sources = EXCLUDED.sources, transformations = EXCLUDED.transformations, quality_gates = EXCLUDED.quality_gates
                """,
                tenant,
                str(definition.get("feature_id")),
                str(definition.get("name")),
                str(definition.get("version")),
                str(definition.get("entity_type")),
                str(definition.get("value_type", "unknown")),
                str(definition.get("owner", "phase10")),
                int(definition.get("ttl_hours", 24)),
                _json(definition.get("sources", [])),
                _json(definition.get("transformations", [])),
                _json(definition.get("quality_gates", {})),
            )
        offline = feature_runtime.get("offline_dataset_version") or {}
        if offline:
            await conn.execute(
                """
                INSERT INTO offline_dataset_versions_runtime
                    (tenant_id, dataset_version_id, dataset_name, version, feature_set_id, row_count, entity_count, content_hash, object_uri, point_in_time_safe, missing_event_time_count)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,$11)
                ON CONFLICT (tenant_id, dataset_version_id) DO UPDATE SET object_uri = EXCLUDED.object_uri
                """,
                tenant,
                str(offline.get("dataset_version_id")),
                str(offline.get("dataset_name")),
                str(offline.get("version")),
                str(offline.get("feature_set_id")),
                int(offline.get("row_count", 0)),
                int(offline.get("entity_count", 0)),
                str(offline.get("content_hash")),
                offline.get("object_uri"),
                bool(offline.get("point_in_time_safe", False)),
                int(offline.get("missing_event_time_count", 0)),
            )
        if snapshot.get("snapshot_id"):
            await evidence_commands.capture_features(
                conn,
                tenant=tenant,
                snapshot=snapshot,
                as_of=snapshot_as_of,
                feature_set_id=str(
                    (feature_runtime.get("offline_dataset_version") or {}).get("feature_set_id")
                ),
            )
        model_runtime = outputs.get("model_registry_runtime") or {}
        serving = model_runtime.get("serving_promotion") or {}
        # Retain the refusal in promotion history, but never bind a model version
        # to a dataset rejected for temporal leakage. Its lineage is immutable.
        temporal_block = serving.get(
            "decision"
        ) == "blocked" and "temporal_integrity_unverified" in (serving.get("reasons") or [])
        if not temporal_block:
            for model in [model_runtime.get("champion"), model_runtime.get("challenger")]:
                if model:
                    await record_learning(conn, tenant, "model", model)
        if serving:
            await model_commands.request_promotion(conn, tenant, serving)
        rollback = model_runtime.get("rollback_plan") or {}
        if rollback:
            await model_commands.plan_rollback(conn, tenant, rollback)
    # The platform-owned mirror is best effort and runs only after *all* local
    # rows commit and the connection is released. It must never observe or send
    # a partial local cycle. A mirror error leaves the complete local commit intact.
    if update and not service_owns_learning_update:
        # الجسر الانتقاليّ: كتابة online_learning_updates أعلاه موثوقة ومحفوظة (المنصّة
        # هي مصدر السجلّ المؤقّت). نعكسها best-effort إلى decision-service — الفشل يُسجَّل
        # ولا يُفشِل مسار الطلب ولا يفقد بيانات المنصّة.
        try:
            await _mirror_learning_update_to_service(
                service_payload,
                tenant_id=str(tenant),
            )
        except Exception as e:  # noqa: BLE001 — مِرْآة best-effort: لا تُفشِل الطلب
            logger.warning(
                "decision-service mirror (learning-update %s) فشلت — كتابة المنصّة موثوقة: %s",
                update.get("update_id"),
                e,
            )
    return {"persisted": True}


async def _marketplace(request, kind, record):
    """Only the ERP function writes. Bind both tenant settings before switching role."""
    from shared.owner_calls import platform_caller

    pool = _pool(request)
    if pool is None:
        return _missing_runtime_dependency(request, "db_pool_missing")
    tenant = _uuid(tenant_id_from_request(request))
    if tenant is None:
        raise HTTPException(400, "marketplace_tenant_header_required")
    if kind != "app" and _uuid(record.get("tenant_id")) != tenant:
        raise HTTPException(409, "marketplace_tenant_mismatch")
    try:
        payload = json.dumps(record, default=str, allow_nan=False)
    except ValueError as exc:
        raise HTTPException(422, "marketplace_payload_invalid") from exc
    async with pool.acquire() as conn, conn.transaction():
        await _set_rls_tenant(conn, tenant)
        try:
            async with platform_caller(conn, tenant):
                receipt = await conn.fetchval(
                    "SELECT public.erp_marketplace_command($1::uuid,$2::text,$3::jsonb)",
                    tenant,
                    kind,
                    payload,
                )
        except Exception as exc:
            status = {"23505": 409, "P0002": 404, "22023": 422, "42501": 403}.get(
                getattr(exc, "sqlstate", None)
            )
            if status is None:
                raise
            raise HTTPException(status, "marketplace_command_refused") from exc
        if not isinstance(receipt, UUID):
            raise HTTPException(503, "marketplace_receipt_missing")
    return {"persisted": True, "record_id": str(receipt)}


async def persist_marketplace_app(request: Request, registration: dict[str, Any]) -> dict[str, Any]:
    app = registration.get("app") or {}
    result = await _marketplace(request, "app", app)
    if result["persisted"]:
        result["app_key"] = app["app_id"]
    return result


async def persist_marketplace_installation(
    request: Request, result: dict[str, Any], app_key: str | None = None
) -> dict[str, Any]:
    if not result.get("installed"):
        return _missing_runtime_dependency(request, "installation_not_accepted")
    installation = result["installation"]
    if app_key and app_key != installation.get("app_id"):
        raise HTTPException(409, "marketplace_app_mismatch")
    return await _marketplace(request, "install", installation)


async def persist_webhook_subscription(request: Request, result: dict[str, Any]) -> dict[str, Any]:
    if not result.get("created"):
        return _missing_runtime_dependency(request, "webhook_not_accepted")
    return await _marketplace(request, "webhook", result["webhook"])


async def persist_usage_record(request: Request, result: dict[str, Any]) -> dict[str, Any]:
    if not result.get("recorded"):
        return _missing_runtime_dependency(request, "usage_not_accepted")
    return await _marketplace(request, "usage", result["usage"])


async def persist_phase11_cycle(request: Request, cycle: dict[str, Any]) -> dict[str, Any]:
    pool = _pool(request)
    tenant = _uuid(tenant_id_from_request(request) or cycle.get("tenant_id"))
    field = _uuid((cycle.get("context") or {}).get("field_id") or cycle.get("field_id"))
    tenant_error = _tenant_required(request, tenant)
    if tenant_error is not None:
        return tenant_error
    if pool is None or tenant is None:
        return _missing_runtime_dependency(request, "db_pool_or_x_tenant_id_missing")
    consensus = cycle.get("consensus") or {}
    context = cycle.get("context") or {}
    cycle_id = str(
        cycle.get("cycle_id")
        or consensus.get("consensus_id")
        or f"cycle_{hash(_json(cycle)) & 0xFFFFFFFF:x}"
    )
    async with pool.acquire() as conn, conn.transaction():
        await _set_rls_tenant(conn, tenant)
        await conn.execute(
            """
            INSERT INTO agent_federation_cycles
                (tenant_id, field_id, cycle_id, objective, context_id, consensus_status, selected_action, dispatch_ready, payload)
            VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb)
            ON CONFLICT (cycle_id) DO UPDATE SET payload = EXCLUDED.payload
            """,
            tenant,
            field,
            cycle_id,
            str(cycle.get("objective", "optimize_field_outcome")),
            str(context.get("context_id", "runtime_context")),
            str(consensus.get("status", "unknown")),
            str((consensus.get("selected") or {}).get("action"))
            if isinstance(consensus.get("selected"), dict)
            else None,
            bool((cycle.get("operation_plan") or {}).get("dispatch_ready", False)),
            _json(cycle),
        )
        for proposal in cycle.get("proposals") or []:
            await conn.execute(
                """
                INSERT INTO agent_proposals
                    (tenant_id, cycle_id, proposal_id, agent_role, action, confidence, priority, safety_flags, evidence)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8::jsonb,$9::jsonb)
                ON CONFLICT (proposal_id) DO NOTHING
                """,
                tenant,
                cycle_id,
                str(proposal.get("proposal_id")),
                str(proposal.get("agent_role")),
                str(proposal.get("action")),
                float(proposal.get("confidence", 0)),
                int(proposal.get("priority", 0)),
                _json(proposal.get("safety_flags", [])),
                _json(proposal.get("evidence", {})),
            )
        runtime_resolution = cycle.get("runtime_resolution") or {}
        if runtime_resolution.get("resolution_id"):
            await conn.execute(
                """
                INSERT INTO agent_conflict_resolutions
                    (tenant_id, field_id, cycle_id, resolution_id, status, selected_action, approval_required, confidence, conflict_reasons, vetoes, ranked_actions, payload)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb,$10::jsonb,$11::jsonb,$12::jsonb)
                ON CONFLICT (resolution_id) DO UPDATE SET payload = EXCLUDED.payload
                """,
                tenant,
                field,
                cycle_id,
                str(runtime_resolution.get("resolution_id")),
                str(runtime_resolution.get("status", "unknown")),
                runtime_resolution.get("selected_action"),
                bool(runtime_resolution.get("approval_required", True)),
                float(runtime_resolution.get("confidence", 0)),
                _json(runtime_resolution.get("conflict_reasons", [])),
                _json(runtime_resolution.get("vetoes", [])),
                _json(runtime_resolution.get("ranked_actions", [])),
                _json(runtime_resolution),
            )
        authority = cycle.get("authority_envelope") or {}
        if authority.get("envelope_id"):
            await conn.execute(
                """
                INSERT INTO agent_authority_envelopes
                    (tenant_id, field_id, cycle_id, envelope_id, allowed_authority, may_execute, may_publish_event, required_next_gate, blocked_reasons, evidence)
                VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9::jsonb,$10::jsonb)
                ON CONFLICT (envelope_id) DO NOTHING
                """,
                tenant,
                field,
                cycle_id,
                str(authority.get("envelope_id")),
                str(authority.get("allowed_authority", "advisory_blocked")),
                bool(authority.get("may_execute", False)),
                bool(authority.get("may_publish_event", False)),
                str(authority.get("required_next_gate", "human_review")),
                _json(authority.get("blocked_reasons", [])),
                _json(authority.get("evidence", {})),
            )
    return {"persisted": True, "cycle_id": cycle_id, "proposals": len(cycle.get("proposals") or [])}


# ────────────────────────────────────────────────────────────────────────────
# v307 producer calls. No runtime grants are added and no actuator is called.
# ────────────────────────────────────────────────────────────────────────────


def _decode(value):
    return json.loads(value) if isinstance(value, str) else value


def _conflict():
    raise HTTPException(409, "command_identity_conflict")


async def _lock_batch(conn, kind, keys):
    """Acquire in a stable order, including a duplicate replay in reverse order."""
    if len(set(keys)) != len(keys) or any(not isinstance(k, str) or not k.strip() for k in keys):
        _conflict()
    for key in sorted(keys):
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1::text,0))", kind + ":" + key
        )


async def previous_plan(conn, tenant, field, plan):
    """An identical retry returns its original plan. Never link it to a new empty plan."""
    commands = plan.get("commands") or []
    if not commands:
        return None
    keys = [cmd.get("idempotency_key") for cmd in commands]
    await _lock_batch(conn, "outbox", keys)
    rows = await conn.fetch(
        """SELECT o.execution_plan_id, o.idempotency_key, o.command_id, o.actuator_type,
                  o.protocol, o.target_id, o.command, o.field_id, p.recommendation_id,
                  p.source_state_id, p.mode, p.status, p.safety_gate, p.verification_plan,
                  (SELECT count(*) FROM actuator_command_outbox a
                   WHERE a.tenant_id=$1 AND a.execution_plan_id=p.id) AS n
             FROM actuator_command_outbox o JOIN autonomous_execution_plan p
               ON p.id=o.execution_plan_id AND p.tenant_id=o.tenant_id AND p.field_id=o.field_id
            WHERE o.tenant_id=$1 AND o.idempotency_key=ANY($2::text[])""",
        tenant,
        keys,
    )
    if not rows:
        return None
    if len(rows) != len(commands) or len({r["execution_plan_id"] for r in rows}) != 1:
        _conflict()
    by_key = {c["idempotency_key"]: c for c in commands}
    for row in rows:
        cmd = by_key[row["idempotency_key"]]
        if (
            row["field_id"] != field
            or row["n"] != len(commands)
            or any(
                row[k] != str(cmd.get(k))
                for k in ("command_id", "actuator_type", "protocol", "target_id")
            )
            or any(
                row[k] != str(plan.get(k))
                for k in ("recommendation_id", "source_state_id", "mode", "status")
            )
            or _decode(row["command"]) != cmd.get("command")
            or _decode(row["safety_gate"]) != plan.get("safety_gate", {})
            or _decode(row["verification_plan"]) != plan.get("verification_plan", {})
        ):
            _conflict()
    return rows[0]["execution_plan_id"]


async def enqueue_command(conn, tenant, field, plan_id, cmd):
    async with platform_caller(conn, tenant):
        await conn.execute(
            "SELECT public.write_actuator_command_outbox_enqueue("
            "$1::uuid,$2::uuid,$3::uuid,$4::text,$5::text,$6::text,$7::text,$8::jsonb,$9::text)",
            tenant,
            field,
            plan_id,
            str(cmd["command_id"]),
            str(cmd["actuator_type"]),
            str(cmd["protocol"]),
            str(cmd["target_id"]),
            json.dumps(cmd["command"], allow_nan=False),
            cmd["idempotency_key"],
        )
    # A conflicting global idempotency key may belong to a different tenant. The
    # function uses ON CONFLICT DO NOTHING. No receipt here means no local commit.
    if not await conn.fetchval(
        """SELECT EXISTS(SELECT 1 FROM actuator_command_outbox
               WHERE tenant_id=$1 AND field_id=$2 AND execution_plan_id=$3
                 AND command_id=$4 AND idempotency_key=$5)""",
        tenant,
        field,
        plan_id,
        cmd["command_id"],
        cmd["idempotency_key"],
    ):
        _conflict()


async def record_dispatches(conn, tenant, field, execution, batch):
    """Keep terminal and claimed dispatches immutable on a producer replay."""
    results = batch.get("results") or []
    await _lock_batch(conn, "dispatch:" + str(tenant), [r.get("envelope_id") for r in results])
    for result in results:
        expected = (
            field,
            execution["execution_id"],
            batch["dispatch_batch_id"],
            result["command_id"],
            result["protocol"],
            result["target_id"],
        )
        previous = await conn.fetchrow(
            """SELECT field_id, execution_id, dispatch_batch_id, command_id, protocol, target_id
                 FROM iot_command_dispatch WHERE tenant_id=$1 AND envelope_id=$2""",
            tenant,
            result["envelope_id"],
        )
        if previous:
            if tuple(previous) != expected:
                _conflict()
            continue
        async with platform_caller(conn, tenant):
            await conn.execute(
                "SELECT public.write_iot_command_dispatch_dispatch("
                "$1::uuid,$2::uuid,$3::text,$4::text,$5::text,$6::text,$7::text,$8::text,"
                "$9::text,$10::boolean,$11::text,$12::jsonb,$13::jsonb)",
                tenant,
                field,
                execution["execution_id"],
                batch["dispatch_batch_id"],
                result["envelope_id"],
                result["command_id"],
                result["protocol"],
                result["target_id"],
                result["status"],
                bool(result.get("physical_effect")),
                result.get("reason"),
                json.dumps(result.get("adapter_receipt") or {}, allow_nan=False),
                json.dumps(result.get("verification_contract") or {}, allow_nan=False),
            )
    return len(results)


# ────────────────────────────────────────────────────────────────────────────
# Call the tenant-bound Agriai Phase 10 commands inside the caller's transaction.
# ────────────────────────────────────────────────────────────────────────────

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
