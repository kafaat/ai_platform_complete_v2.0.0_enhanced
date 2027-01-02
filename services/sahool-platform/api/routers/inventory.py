"""api/routers/inventory.py — المخزون (Inventory: items/batches/expiring)
========================================================================
شريحة من تفكيك ``api/main.py`` إلى وحدات ``APIRouter`` (نمط P0).

تشارك مراجعات المورّد والتشغيلة مسارات المخزون الحالية وتتحقّق من دور المالك.

الاعتماديّات المشتركة (التبعيات/النماذج/المساعِدات) تبقى مُعرَّفة في ``api.main``
وتُستورَد من هنا تفادياً لكسر ``_rebuild_pydantic_models`` واستيرادات الاختبارات.
لتفادي الاستيراد الدائريّ: ``api.main`` يستورد هذا الموجِّه في نهايته فقط.
"""

from __future__ import annotations

import json
from datetime import date
from importlib import import_module
from itertools import groupby
from operator import itemgetter
from typing import Literal
from uuid import UUID

from core.authorization import Permission, has_permission
from core.canonical_schemas import UserRole, UserSchema
from core.engines.input_traceability import distribution_cells
from core.farm_operations_ledger import (
    LAB_STORAGE_DIGEST_SQL,
    current_lab_release_sql,
    fetch_operation_records,
)
from core.inventory_units import stock_in_item_unit
from fastapi import APIRouter, Depends, HTTPException, Query, Response

from api.command_store import CommandStore
from api.farm_scope import on_visible_field, on_visible_operation
from api.idempotency import _idem_key, _idempotent, model_digest, request_digest
from api.inventory_models import (
    InventoryBatchHoldRequest,
    InventoryBatchRequest,
    InventoryItemRequest,
    InventoryLabEvidence,
    InventorySupplierReview,
    validate_inventory_lab_evidence,
    verified_supplier_name,
)
from api.platform_runtime import (
    _emit_domain_event,
    _parse_date,
    get_pool,
    require_permission,
    tenant_connection,
)

supplier_commands = import_module("services.mcp_servers.input_supplier_commands")
router = APIRouter()


def _receipt_digest(req, scope=None):
    # Keep historical command keys replayable when the new fields are absent.
    effective = req.model_dump(mode="json")
    for key in ("production_date", "composition", "supplier_id", "lab_evidence"):
        if effective.get(key) is None:
            effective.pop(key, None)
    return request_digest(effective if scope is None else {"scope": scope, "request": effective})


def _check_receipt(req, production, received, expiry, trace_required):
    if trace_required and not (
        production
        and expiry
        and (req.batch_code or "").strip()
        and ((req.supplier or "").strip() or req.supplier_id)
    ):
        raise HTTPException(422, "inventory_pesticide_trace_required")
    if (
        received > date.today()
        or (production and production > received)
        or (expiry and received > expiry)
    ):
        raise HTTPException(422, "inventory_invalid_batch_chronology")


@router.post("/api/v1/inventory/items", status_code=201)
async def create_inventory_item(
    req: InventoryItemRequest | InventorySupplierReview,
    idem: str | None = Depends(_idem_key),
    user: UserSchema = Depends(require_permission(Permission.INVENTORY_MANAGE)),
):
    import uuid as _uuid

    if isinstance(req, InventorySupplierReview):
        return await _review_supplier(req, idem, user)
    # market_products.product_id is a global UUID primary key. Use a separate
    # namespace so two concurrent imports cannot create multiple stock items.
    if req.market_product_id:
        _require_owner(user)
        item_id = "inv_market_" + req.market_product_id.hex
    else:
        item_id = "inv_" + _uuid.uuid4().hex[:12]
    async with tenant_connection(user) as conn:

        async def _work():
            if req.market_product_id:
                bound = await supplier_commands.lock_matching_input_product(
                    conn,
                    str(user.tenant_id),
                    req.market_product_id,
                    req.category,
                    req.name,
                )
                if not bound:
                    raise HTTPException(422, "inventory_market_product_mismatch")
            inserted = await conn.execute(
                """INSERT INTO inventory_items
                    (item_id, tenant_id, category, name, unit, reorder_level, notes, composition)
                   VALUES ($1, $2::uuid, $3, $4, $5, $6, $7, $8::jsonb)
                   ON CONFLICT (item_id) DO NOTHING""",
                item_id,
                str(user.tenant_id),
                req.category,
                req.name,
                req.unit,
                req.reorder_level,
                req.notes,
                req.composition.model_dump_json() if req.composition else None,
            )
            if inserted == "INSERT 0 0":
                raise HTTPException(409, "inventory_item_already_exists")
            await _emit_domain_event(
                conn,
                user,
                "INVENTORY_ITEM_CREATED",
                "inventory_item",
                item_id,
                {"category": req.category, "name": req.name},
            )
            return {"item_id": item_id, "name": req.name, "message_ar": "أُضيف عنصر المخزون"}

        # idempotent عند توفّر مفتاح (إعادة الموبايل لا تُكرّر)؛ وإلّا تنفيذ عاديّ.
        if idem:
            result = await _idempotent(
                CommandStore(get_pool(), conn=conn),
                idem,
                _work,
                command_type="inventory.item.create",
                actor_id=str(user.user_id),
                tenant_id=str(user.tenant_id),
                payload={"item_id": item_id},
                request_digest=_receipt_digest(req),
            )
        else:
            result = await _work()
    return result


@router.get("/api/v1/inventory/items")
async def list_inventory_items(
    user: UserSchema = Depends(require_permission(Permission.INVENTORY_VIEW)),
    unit_breakdown: bool = False,
    review: Literal["identity", "supplier_quality", "distribution"] | None = None,
    subject_id: str | None = None,
    response: Response = None,
):
    """Default stock list or owner review. Supply subject_id with an identity alias,
    supplier UUID for supplier_quality, or exact lot ID for regional distribution.
    """
    if review is not None or subject_id is not None:
        _require_owner(user)
        term = (subject_id or "").strip()
        if unit_breakdown or not review or not term or len(term) > 120:
            raise HTTPException(422, "invalid_inventory_review")
        if not has_permission(user, Permission.INVENTORY_MANAGE):
            raise HTTPException(403, "inventory_review_forbidden")
        if response is not None:
            response.headers["Cache-Control"] = "private, no-store"
        async with tenant_connection(user, read_only=True, consistent_snapshot=True) as conn:
            tenant = str(user.tenant_id)
            if review == "identity":
                return await supplier_commands.commercial_identity(conn, tenant, term)
            if review == "supplier_quality":
                try:
                    supplier = UUID(term)
                except ValueError as exc:
                    raise HTTPException(422, "invalid_supplier_id") from exc
                report = await supplier_quality(conn, tenant, supplier)
            else:
                from api.routers.farm_operations_ledger import _require_enabled

                _require_enabled()
                if not has_permission(user, Permission.ACTIVITY_VIEW):
                    raise HTTPException(403, "inventory_review_forbidden")
                report = await batch_distribution(
                    conn, tenant, term, on_visible_operation("farm_operation_ledger")
                )
            if report is None:
                raise HTTPException(404, "inventory_review_not_found")
            return report
    async with tenant_connection(user) as conn:
        rows = await conn.fetch(
            f"""SELECT i.item_id, i.category, i.name, i.unit, i.reorder_level, i.composition::text AS composition,
                      COALESCE(b.unit, i.unit) AS batch_unit, SUM(b.quantity) AS quantity
               FROM inventory_items i
               LEFT JOIN inventory_batches b ON b.item_id = i.item_id AND b.tenant_id = i.tenant_id
                   AND b.received_at <= CURRENT_DATE AND NOT b.on_hold
                   AND {current_lab_release_sql()}
                   AND (b.expiry_date IS NULL OR b.expiry_date >= CURRENT_DATE)
               GROUP BY i.item_id, COALESCE(b.unit, i.unit)
               ORDER BY i.category, i.name, i.item_id, batch_unit"""
        )
    return inventory_catalogue(rows, unit_breakdown)


@router.post("/api/v1/inventory/items/{item_id}/batches", status_code=201)
async def add_inventory_batch(
    item_id: str,
    req: InventoryBatchRequest | InventoryBatchHoldRequest,
    idem: str | None = Depends(_idem_key),
    user: UserSchema = Depends(require_permission(Permission.INVENTORY_MANAGE)),
):
    import uuid as _uuid

    if isinstance(req, InventoryBatchHoldRequest):
        return await _change_batch_hold(item_id, req, idem, user)

    batch_id = "bat_" + _uuid.uuid4().hex[:12]
    production = _parse_date(req.production_date, "production_date")
    expiry = _parse_date(req.expiry_date, "expiry_date")
    received = _parse_date(req.received_at, "received_at") or date.today()
    async with tenant_connection(user) as conn:

        async def _work():
            # تأكّد من وجود العنصر ضمن المستأجر (RLS يمنع عنصر مستأجر آخر)
            # Existing mobile and web clients have no production date. Require full
            # trace for labelled pesticides without invalidating older catalogue items.
            trace_required = await conn.fetchval(
                """SELECT category='pesticide' AND composition IS NOT NULL
                   FROM inventory_items WHERE item_id=$1 AND tenant_id=$2::uuid FOR SHARE""",
                item_id,
                str(user.tenant_id),
            )
            if trace_required is None:
                raise HTTPException(status_code=404, detail="عنصر المخزون غير موجود")
            _check_receipt(req, production, received, expiry, trace_required)
            if trace_required and req.supplier_id is None:
                raise HTTPException(422, "inventory_supplier_id_required")
            supplier, approval = await _supplier_snapshot(conn, req, str(user.tenant_id), received)
            await conn.execute(
                """INSERT INTO inventory_batches
                    (batch_id, tenant_id, item_id, quantity, unit, batch_code,
                     expiry_date, received_at, supplier, notes, production_date, supplier_id, supplier_approval)
                   VALUES ($1, $2::uuid, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12::uuid, $13::jsonb)""",
                batch_id,
                str(user.tenant_id),
                item_id,
                req.quantity,
                req.unit,
                req.batch_code,
                expiry,
                received,
                supplier,
                req.notes,
                production,
                req.supplier_id,
                approval,
            )
            await _emit_domain_event(
                conn,
                user,
                "INVENTORY_BATCH_ADDED",
                "inventory_batch",
                batch_id,
                {"item_id": item_id, "quantity": req.quantity},
            )
            return {
                "batch_id": batch_id,
                "item_id": item_id,
                "supplier_verified": approval is not None,
                "message_ar": "أُضيفت الدفعة",
            }

        # idempotent عند توفّر مفتاح (إعادة الموبايل لا تُكرّر)؛ وإلّا تنفيذ عاديّ.
        if idem:
            result = await _idempotent(
                CommandStore(get_pool(), conn=conn),
                idem,
                _work,
                command_type="inventory.batch.add",
                actor_id=str(user.user_id),
                tenant_id=str(user.tenant_id),
                payload={"batch_id": batch_id, "item_id": item_id},
                request_digest=_receipt_digest(req, item_id),
            )
        else:
            result = await _work()
    return result


@router.get("/api/v1/inventory/expiring")
async def list_expiring_batches(
    days: int = Query(30, ge=1, le=3650),  # مقيّد 1..10 سنوات (لا سالب/ضخم)
    user: UserSchema = Depends(require_permission(Permission.INVENTORY_VIEW)),
    batch_id: str | None = None,
):
    """Expiry feed, or exact lookup including depleted and undated lots for recall."""
    if batch_id is not None and not 1 <= len(batch_id.strip()) <= 50:
        raise HTTPException(422, "inventory_invalid_batch_id")
    async with tenant_connection(user) as conn:
        rows = await conn.fetch(
            f"""SELECT b.batch_id, b.item_id, i.name, b.quantity, b.unit, b.expiry_date,
                      b.production_date, b.batch_code, b.on_hold, b.hold_revision,
                      b.supplier_id IS NOT NULL AS supplier_verified,
                      b.recall_alert_id IS NOT NULL AS recalled,
                      NOT b.on_hold AND NOT {current_lab_release_sql()} AS lab_release_invalidated,
                      jsonb_array_length(b.lab_reports) AS lab_report_count
               FROM inventory_batches b
               JOIN inventory_items i ON i.item_id = b.item_id AND i.tenant_id = b.tenant_id
               WHERE b.tenant_id=$3::uuid AND (b.batch_id=$2 OR ($2::text IS NULL AND b.expiry_date IS NOT NULL
                 AND b.expiry_date <= CURRENT_DATE + make_interval(days => $1)
                 AND b.quantity > 0))
               ORDER BY b.expiry_date ASC""",
            days,
            batch_id,
            str(user.tenant_id),
        )
    return [
        {
            "batch_id": r["batch_id"],
            "item_id": r["item_id"],
            "name": r["name"],
            "quantity": float(r["quantity"]),
            "unit": r["unit"],
            "production_date": r["production_date"].isoformat() if r["production_date"] else None,
            "batch_code": r["batch_code"],
            "on_hold": r["on_hold"],
            "hold_revision": r["hold_revision"],
            "supplier_verified": r["supplier_verified"],
            "recalled": r["recalled"],
            "lab_release_invalidated": r["lab_release_invalidated"],
            "lab_report_count": r["lab_report_count"],
            "expiry_date": r["expiry_date"].isoformat() if r["expiry_date"] else None,
        }
        for r in rows
    ]


def inventory_catalogue(rows, unit_breakdown: bool) -> list[dict]:
    """Group per-unit stock rows into the catalogue. Pure: no connection, no request.

    An unconvertible unit is uncertainty about THAT item, so it stays scoped to it: the total
    and low_stock are null (never a guessed number) and the rest of the catalogue is served.
    Deployed clients that call without unit_breakdown already read both as nullable; refusing
    the whole list (409) made every item unreachable for them (Devin review on #1666).
    """
    items = []
    for item_id, group in groupby(rows, key=itemgetter("item_id")):
        unit_rows = list(group)
        first = unit_rows[0]
        amounts = {r["batch_unit"]: r["quantity"] for r in unit_rows if r["quantity"] is not None}
        total = stock_in_item_unit(first["unit"], amounts)
        level = first["reorder_level"]
        item = {
            "item_id": item_id,
            "category": first["category"],
            "name": first["name"],
            "unit": first["unit"],
            "reorder_level": float(level) if level is not None else None,
            "total_quantity": float(total) if total is not None else None,
            "low_stock": (level is not None and total <= level) if total is not None else None,
        }
        if first.get("composition"):
            item["composition"] = json.loads(first["composition"])
        if total is None:
            item["unit_conversion_unavailable"] = True
        if unit_breakdown:
            item["quantities_by_unit"] = [
                {"unit": unit, "quantity": float(quantity)} for unit, quantity in amounts.items()
            ]
        items.append(item)
    return items


async def _change_batch_hold(item_id, req, idem, user):
    """Serialize a disposition with deductions on the very same tenant batch."""
    if not idem:
        raise HTTPException(428, "inventory_hold_requires_idempotency_key")
    if req.action in ("record_lab", "recall"):
        _require_owner(user)
    tenant = str(user.tenant_id)
    actor = str(user.user_id)
    async with tenant_connection(user) as conn:

        async def _work():
            row = await conn.fetchrow(
                """SELECT on_hold, hold_revision, production_date, CURRENT_DATE AS checked_on,
                   recall_alert_id, (lab_reports -> -1)::text AS last_report FROM inventory_batches
                   WHERE batch_id=$1 AND tenant_id=$2::uuid AND item_id=$3 FOR UPDATE""",
                req.batch_id,
                tenant,
                item_id,
            )
            if row is None:
                raise HTTPException(404, "inventory_batch_not_found_for_tenant")
            if row["hold_revision"] != req.expected_revision:
                raise HTTPException(409, "inventory_hold_stale_revision")
            if row["recall_alert_id"]:
                raise HTTPException(409, "inventory_batch_recalled")
            hold = req.action != "release"
            if req.action in ("hold", "release") and row["on_hold"] == hold:
                raise HTTPException(409, "inventory_hold_unchanged")
            report = None
            alert_id = None
            if req.action == "recall":
                alert_id = await _record_recall_alert(
                    conn, tenant, req.batch_id, req.expected_revision + 1
                )
            elif req.action == "record_lab" or (not hold and row["last_report"]):
                report = await _check_lab(conn, user, row, req.lab_evidence)
            revision = await conn.fetchval(
                """UPDATE inventory_batches SET on_hold=$4, hold_revision=hold_revision+1,
                          hold_reason=$5, hold_actor=$6, hold_changed_at=clock_timestamp(),
                          recall_alert_id=$7, lab_reports=lab_reports || COALESCE($8::jsonb,'[]'::jsonb)
                   WHERE batch_id=$1 AND tenant_id=$2::uuid AND item_id=$3
                   RETURNING hold_revision""",
                req.batch_id,
                tenant,
                item_id,
                hold,
                req.reason,
                actor,
                alert_id,
                report,
            )
            return {
                "batch_id": req.batch_id,
                "item_id": item_id,
                "on_hold": hold,
                "hold_revision": revision,
                **({"recall_alert_id": alert_id} if alert_id else {}),
            }

        return await _idempotent(
            CommandStore(get_pool(), conn=conn),
            idem,
            _work,
            command_type="inventory.batch.disposition",
            actor_id=actor,
            tenant_id=tenant,
            payload={"item_id": item_id, **req.model_dump(mode="json")},
            request_digest=_receipt_digest(req, [item_id, actor]),
        )


async def _record_recall_alert(conn, tenant: str, batch_id: str, revision: int) -> str:
    """Write an in-app notice inside the disposition transaction, or abort the recall.

    Inventory batches are tenant-wide. No field means owner-only under farm
    scope enforcement and tenant alert readers otherwise. Keep private review
    details out of the feed and do not enqueue external notifications.
    """
    from hashlib import sha256

    identity = json.dumps([tenant, batch_id, revision], separators=(",", ":")).encode()
    alert_id = "alr_recall_" + sha256(identity).hexdigest()[:32]
    await conn.execute(
        """INSERT INTO alerts
               (alert_id, tenant_id, field_id, alert_type, severity, title_ar, message_ar, status)
           VALUES ($1, $2::uuid, NULL, 'other', 'critical', $3, $4, 'active')""",
        alert_id,
        tenant,
        "استدعاء دفعة من المخزون",
        f"أوقف استخدام الدفعة {batch_id} وتوزيعها وراجع سجل حركتها. رقم المراجعة {revision}.",
    )
    return alert_id


def _require_owner(user):
    if user.role != UserRole.OWNER:
        raise HTTPException(403, "inventory_owner_required")


async def _review_supplier(req, idem, user):
    _require_owner(user)
    if not idem:
        raise HTTPException(428, "inventory_supplier_requires_idempotency_key")
    tenant, actor = str(user.tenant_id), str(user.user_id)
    approve = req.action == "approve_supplier"
    async with tenant_connection(user) as conn:

        async def _work():
            revision = await supplier_commands.review_input_supplier(
                conn,
                tenant,
                actor if approve else None,
                supplier_id=req.supplier_id,
                expected_revision=req.expected_revision,
                approval_ref=req.approval_ref if approve else None,
                approved_from=req.approved_from,
                approved_until=req.approved_until,
            )
            if revision is None:
                raise HTTPException(409, "inventory_supplier_review_conflict")
            return {"supplier_id": str(req.supplier_id), "revision": revision, "action": req.action}

        return await _idempotent(
            CommandStore(get_pool(), conn=conn),
            idem,
            _work,
            command_type="inventory.supplier.review",
            actor_id=actor,
            tenant_id=tenant,
            payload=req.model_dump(mode="json"),
            request_digest=model_digest(req, [actor]),
        )


async def _supplier_snapshot(conn, req, tenant, received):
    if req.supplier_id is None:
        return req.supplier, None
    row = await supplier_commands.lock_input_supplier(conn, tenant, req.supplier_id)
    try:
        name = verified_supplier_name(row, received, req.supplier)
    except ValueError as exc:
        raise HTTPException(409, str(exc)) from exc
    return name, json.dumps(dict(row), default=str)


async def _check_lab(conn, user, row, evidence):
    """Serialize reuse checks on the tenant document. Revalidate the last report at release."""
    _require_owner(user)
    if not has_permission(user, Permission.DOCUMENT_VIEW):
        raise HTTPException(403, "inventory_document_view_required")
    record = json.loads(row["last_report"]) if row["last_report"] else {}
    previous = record.get("evidence")
    releasing = evidence is None
    if releasing:
        evidence = InventoryLabEvidence.model_validate(previous)
        if evidence.result != "pass":
            raise HTTPException(409, "inventory_lab_release_blocked")
    tenant = str(user.tenant_id)
    document = await conn.fetchrow(
        f"""SELECT tenant_id,doc_id,category,version,storage_ref,field_id,
            {LAB_STORAGE_DIGEST_SQL} AS storage_digest
        FROM documents WHERE tenant_id=$1::uuid AND doc_id=$2 AND field_id IS NULL
        AND {on_visible_field("documents.field_id")} FOR UPDATE""",
        tenant,
        evidence.doc_id,
    )
    try:
        validate_inventory_lab_evidence(
            evidence,
            document,
            tenant_id=tenant,
            production_date=row["production_date"],
            checked_on=row["checked_on"],
        )
    except ValueError as exc:
        raise HTTPException(422, str(exc)) from exc
    if releasing:
        if record.get("storage_digest") != document["storage_digest"]:
            raise HTTPException(422, "inventory_lab_document_unavailable")
        return None
    if previous and (
        evidence.reported_on < previous["reported_on"]
        or evidence.sampled_on < previous["sampled_on"]
    ):
        raise HTTPException(409, "inventory_lab_older_report")
    if await conn.fetchval(
        """SELECT EXISTS(SELECT 1 FROM inventory_batches
        WHERE tenant_id=$1::uuid AND lab_reports @> $2::jsonb)""",
        tenant,
        json.dumps([{"evidence": {"doc_id": evidence.doc_id}}]),
    ):
        raise HTTPException(409, "inventory_lab_report_already_used")
    return json.dumps(
        [
            {
                "evidence": evidence.model_dump(),
                "storage_digest": document["storage_digest"],
                "reviewed_by": str(user.user_id),
                "revision": row["hold_revision"] + 1,
            }
        ]
    )


async def supplier_quality(conn, tenant: str, supplier: UUID) -> dict | None:
    """Latest reported outcome per lot. A recall is not proof of return to a supplier."""
    if not await supplier_commands.input_supplier_exists(conn, tenant, supplier):
        return None
    row = await conn.fetchrow(
        """SELECT count(b.batch_id) AS lots,
                  count(*) FILTER (WHERE b.recall_alert_id IS NOT NULL) AS recalled,
                  count(*) FILTER (WHERE b.lab_reports->-1->'evidence'->>'result'='pass') AS passed,
                  count(*) FILTER (WHERE b.lab_reports->-1->'evidence'->>'result'='fail') AS failed,
                  count(*) FILTER (WHERE b.lab_reports->-1->'evidence'->>'result'='inconclusive')
                      AS inconclusive
             FROM inventory_batches b
            WHERE b.tenant_id=$1::uuid AND b.supplier_id=$2::uuid""",
        tenant,
        supplier,
    )
    tested = row["passed"] + row["failed"]
    return {
        **dict(row),
        "supplier_id": str(supplier),
        "basis": "latest_report_per_lot",
        "conclusive_lots": tested,
        "rejection_rate": row["failed"] / tested if tested else None,
        "recall_rate": row["recalled"] / row["lots"] if row["lots"] else None,
        "small_sample": tested < 5,
        "supplier_return_rate": None,
        "return_evidence": "unavailable",
    }


async def batch_distribution(conn, tenant: str, batch_id: str, visibility: str) -> dict | None:
    """Reuse the ledger's retained receipt rule; a partial page cannot establish a distribution."""
    lot = await conn.fetchrow(
        """SELECT CURRENT_DATE AS as_of, b.supplier_id, b.received_at, b.recall_alert_id IS NOT NULL AS recalled,
                  a.alert_id IS NOT NULL AS internal_alert_found
             FROM inventory_batches b
             LEFT JOIN alerts a ON a.alert_id=b.recall_alert_id AND a.tenant_id=b.tenant_id
            WHERE b.tenant_id=$1::uuid AND b.batch_id=$2""",
        tenant,
        batch_id,
    )
    if not lot:
        return None
    page = await fetch_operation_records(
        conn,
        tenant_id=tenant,
        visible_operation_sql=visibility,
        field_id=None,
        season_id=None,
        task_id=None,
        date_range=(None, None),
        inventory_batch_id=batch_id,
        farm_id=None,
    )
    review = {
        **dict(lot),
        "basis": page["source"],
        "external_delivery_verified": False,
        "truncated": page["truncated"],
    }
    if page["truncated"]:
        return {**review, "cells": [], "incomplete": True}
    entries = page["entries"]
    fields = list({row["field_id"] for row in entries if row["field_id"]})
    rows = await conn.fetch(
        "SELECT field_id, region FROM fields WHERE tenant_id=$1::uuid AND field_id=ANY($2::text[])",
        tenant,
        fields,
    )
    return {
        **review,
        **distribution_cells(
            entries, {r["field_id"]: r["region"] for r in rows}, as_of=lot["as_of"]
        ),
    }
