"""api/routers/harvest_traceability.py — تتبّع سلسلة الإمداد (farm-to-market) — v65.

دفعات الحصاد (harvest_lots) + سلسلة الحيازة append-only (custody_chain_events).
يكمّل input-traceability (تتبّع مدخلات الحقل) بالتتبّع من الحصاد إلى السوق. المنطق
النقيّ في core/engines/harvest_traceability؛ هنا المسارات + القاعدة (العزل عبر
tenant_connection/RLS). النماذج مركزيّة في api.main كبقيّة الميزات.

الكتابات (إنشاء الدفعة + تسجيل حدث الحيازة) مغلَّفة بـidempotency عبر Idempotency-Key
(إعادة الموبايل offline لا تُكرّر) — نفس نمط create_season/create_activity.
"""

from __future__ import annotations

import asyncio
import json as _json
import math
import uuid as _uuid
from datetime import datetime
from typing import Annotated, Any

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException, Query, Request
from fastapi.encoders import jsonable_encoder
from pydantic import BaseModel, ConfigDict, Field, model_validator

from api.command_store import CommandStore
from api.harvest_models import (
    _CUSTODY_EVENT_SELECT,
    _HARVEST_LOT_SELECT,
    CustodyEventCreateRequest,
    CustodyEventSummary,
    HarvestLotCreateRequest,
    HarvestLotSummary,
    HarvestReconciliationRequest,
    _row_to_custody_event,
    _row_to_harvest_lot,
    check_lot_write,
    check_manufacturing_supply,
    create_branded_listing,
    lot_scope,
    read_harvest_review,
    reconcile_harvest,
)
from api.idempotency import _idem_key, _idempotent, model_digest
from api.platform_runtime import (
    _assert_field_in_tenant,
    _clamp_list_window,
    _db_unavailable,
    _emit_domain_event,
    _parse_date,
    get_pool,
    require_permission,
    tenant_connection,
)
from api.service_token_auth import _require_service_token, verify_platform_internal_tenant

router = APIRouter()


def _parse_dt(value: str, field: str) -> datetime:
    """ISO datetime → datetime واعٍ (الساذج = UTC)؛ 422 واضحة على قيمة غير صالحة."""
    from core.engines.harvest_traceability import parse_occurred_at

    try:
        return parse_occurred_at(value)
    except (ValueError, AttributeError, TypeError) as e:
        raise HTTPException(status_code=422, detail=f"{field}: زمن ISO غير صالح") from e


# v278 adds market_sales_listings.harvest_lot_id. Code and schema ship separately: until the
# migration is applied a listing cannot name a lot, so no listing reserves anything on one.
# pg_attribute is readable by every role, unlike information_schema, which filters by privilege.
_LISTING_LOT_COLUMN_SQL = (
    "SELECT EXISTS (SELECT 1 FROM pg_attribute WHERE attrelid = "
    "to_regclass('market_sales_listings') AND attname = 'harvest_lot_id' AND NOT attisdropped)"
)
_listing_lot_column_present = False


async def _listings_link_lots(conn) -> bool:
    """Whether listings can name a harvest lot yet. Only presence is cached: a later v278 counts."""
    global _listing_lot_column_present
    if not _listing_lot_column_present:
        _listing_lot_column_present = bool(await conn.fetchval(_LISTING_LOT_COLUMN_SQL))
    return _listing_lot_column_present


async def _listing_reservation(conn, harvest_lot_id: str, event_type: str, details) -> tuple:
    """Active market listings on the lot reserve their quantity (v278).

    Returns (reserved_kg, listing_id). A sale naming ``event_details.listing_id`` fulfils that
    listing: it is not counted as reserved and is closed in the same transaction. Naming a listing
    that is not active on this lot is refused (409), so a sale cannot release another offer's
    reservation. Called under the lot's FOR UPDATE lock, the lock the market server takes too.
    Before v278 no listing names a lot: nothing is reserved, and naming a listing answers 503."""
    if event_type not in ("sales", "manufacturing"):
        return 0, None
    listing_id = (details or {}).get("listing_id") if isinstance(details, dict) else None
    listing_id = str(listing_id).strip() if listing_id else None
    if listing_id is not None:
        try:
            _uuid.UUID(listing_id)
        except ValueError:
            raise HTTPException(status_code=422, detail="listing_id ليس UUID") from None
    if not await _listings_link_lots(conn):
        if listing_id is not None:
            raise HTTPException(
                status_code=503, detail="ربط عروض البيع بدفعات الحصاد ينتظر تطبيق الهجرة v278"
            )
        return 0, None
    if listing_id is not None:
        if not await conn.fetchval(
            "SELECT 1 FROM market_sales_listings sale WHERE listing_id = $1::uuid "
            "AND harvest_lot_id = $2 AND status = 'active' "
            "AND (to_jsonb(sale)->>'brand_entitlement_id' IS NULL "
            "OR CURRENT_DATE BETWEEN available_from AND available_until)",
            listing_id,
            harvest_lot_id,
        ):
            raise HTTPException(
                status_code=409, detail="عرض البيع المُشار إليه غير نشط على هذه الدفعة"
            )
    reserved = await conn.fetchval(
        "SELECT COALESCE(sum(quantity_kg), 0) FROM market_sales_listings "
        "WHERE harvest_lot_id = $1 AND status = 'active' "
        "AND ($2::uuid IS NULL OR listing_id <> $2::uuid)",
        harvest_lot_id,
        listing_id,
    )
    return reserved or 0, listing_id


# ─── DW-02: the platform alone writes market_sales_listings ─────────────────────────────
#
# The market MCP server used to insert listings itself, taking the harvest lot's FOR UPDATE
# lock in its own transaction while the platform closed them on a custody sale. The whole
# transaction now runs here: lock the lot, check what it still holds, insert the listing. The
# MCP server validates its tool arguments and calls this route.


class MarketListingCreateRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    tenant_id: str = Field(..., min_length=1, max_length=64)
    batch_id: str | None = Field(default=None, max_length=64)
    harvest_lot_id: str | None = Field(default=None, max_length=50)
    brand_entitlement_id: _uuid.UUID | None = None
    crop_type: str = Field(..., min_length=1, max_length=100)
    quantity_kg: float = Field(strict=True, gt=0, le=9_999_999_999.99, multiple_of=0.01)
    price_per_kg_usd: float = Field(strict=True, gt=0, le=999_999.9999, multiple_of=0.0001)
    quality_grade: str = Field(default="ungraded", max_length=40)
    certifications: list[str] = Field(default_factory=list)
    available_from: str | None = None
    available_until: str | None = None
    pickup_location: str = Field(default="", max_length=300)
    notes: str = Field(default="", max_length=2000)

    @model_validator(mode="after")
    def branded_lot(self):
        if self.brand_entitlement_id and (not self.harvest_lot_id or self.batch_id):
            raise ValueError("brand_requires_single_harvest_lot")
        return self


_INSERT_LISTING_SQL = (
    "INSERT INTO market_sales_listings (tenant_id, batch_id, crop_type, quantity_kg, "
    "price_per_kg_usd, quality_grade, certifications, available_from, available_until, "
    "pickup_location, notes, status, harvest_lot_id) "
    "VALUES ($1::uuid, $2::uuid, $3, $4, $5, $6, $7, $8, $9, $10, $11, 'active', $12) "
    "RETURNING listing_id"
)
_INSERT_LISTING_SQL_PRE_V278 = (
    "INSERT INTO market_sales_listings (tenant_id, batch_id, crop_type, quantity_kg, "
    "price_per_kg_usd, quality_grade, certifications, available_from, available_until, "
    "pickup_location, notes, status) "
    "VALUES ($1::uuid, $2::uuid, $3, $4, $5, $6, $7, $8, $9, $10, $11, 'active') "
    "RETURNING listing_id"
)


async def _quality_refused(conn, harvest_lot_id: str, lot) -> bool:
    """Refused by its status, its grade or a failed check in its chain.

    The chain is read because a refused lot that was moved used to take the status of the move.
    """
    from core.engines.harvest_traceability import quality_check_failed

    if lot["status"] == "rejected" or lot["quality_grade"] == "reject":
        return True
    checks = await conn.fetch(
        "SELECT event_details FROM custody_chain_events "
        "WHERE harvest_lot_id = $1 AND event_type = 'quality_check'",
        harvest_lot_id,
    )
    for row in checks:
        details = row["event_details"]
        if quality_check_failed(_json.loads(details) if isinstance(details, str) else details):
            return True
    return False


async def _reserve_from_harvest_lot(conn, harvest_lot_id: str, qty: float) -> None:
    """A listing that names a harvest lot may only offer what the lot still holds (v278).

    Remainder = lot quantity - sales - manufacturing inputs - active listings.
    The lot row is locked FOR UPDATE, the lock a custody sale takes too, so two listings (or a
    listing and a sale) cannot both pass on the same remainder. RLS on harvest_lots makes another
    tenant's lot invisible: it answers 404 like a missing one. An active listing keeps its
    reservation until a sale names it: that over-reserves (a refusal too many), never oversells.
    """
    lot = await conn.fetchrow(
        "SELECT quantity_kg, status, quality_grade FROM harvest_lots "
        "WHERE harvest_lot_id = $1 FOR UPDATE",
        harvest_lot_id,
    )
    if lot is None:
        raise HTTPException(404, "دفعة الحصاد غير موجودة ضمن هذا المستأجِر")
    if lot["status"] in ("sold", "processed") or await _quality_refused(conn, harvest_lot_id, lot):
        state = lot["status"] if lot["status"] in ("sold", "processed") else "rejected"
        raise HTTPException(409, f"دفعة الحصاد في حالة {state} — لا تُعرَض للبيع")
    sold = await conn.fetchval(
        "SELECT COALESCE(sum(quantity_kg), 0) FROM custody_chain_events "
        "WHERE harvest_lot_id = $1 AND event_type IN ('sales','manufacturing')",
        harvest_lot_id,
    )
    listed = await conn.fetchval(
        "SELECT COALESCE(sum(quantity_kg), 0) FROM market_sales_listings "
        "WHERE harvest_lot_id = $1 AND status = 'active'",
        harvest_lot_id,
    )
    remaining = float(lot["quantity_kg"]) - float(sold or 0) - float(listed or 0)
    if qty > remaining + 1e-9:
        raise HTTPException(
            409,
            f"الكمّيّة المعروضة ({qty:g} كغ) تتجاوز المتبقّي من دفعة الحصاد ({max(remaining, 0):g} كغ)",
        )


def _positive_finite(value: float, name: str) -> float:
    if isinstance(value, bool) or not math.isfinite(value) or value <= 0:
        raise HTTPException(422, f"{name} must be a positive finite number")
    return float(value)


@router.post("/internal/market/sales-listings")
async def internal_create_market_listing(
    req: MarketListingCreateRequest,
    request: Request,
    _: None = Depends(_require_service_token),
):
    """Create an active market listing for the tenant the caller signed for (market MCP)."""
    await asyncio.to_thread(verify_platform_internal_tenant, request, req.tenant_id)
    qty = _positive_finite(req.quantity_kg, "quantity_kg")
    price = _positive_finite(req.price_per_kg_usd, "price_per_kg_usd")
    from core.canonical_schemas import UserRole

    actor = UserSchema(
        tenant_id=req.tenant_id, user_id="service:market-mcp", role=UserRole.VIEWER, name_ar=""
    )
    params = [
        req.tenant_id,
        req.batch_id,
        req.crop_type,
        qty,
        price,
        req.quality_grade,
        req.certifications,
        _parse_date(req.available_from, "available_from") if req.available_from else None,
        _parse_date(req.available_until, "available_until") if req.available_until else None,
        req.pickup_location,
        req.notes,
    ]
    try:
        async with tenant_connection(actor) as conn:
            links_lots = await _listings_link_lots(conn)
            if req.harvest_lot_id is not None:
                if not links_lots:
                    raise HTTPException(503, "ربط عروض البيع بدفعات الحصاد ينتظر تطبيق الهجرة v278")
                await _reserve_from_harvest_lot(conn, req.harvest_lot_id, qty)
                if req.brand_entitlement_id:
                    return await create_branded_listing(
                        conn, params, req.harvest_lot_id, req.brand_entitlement_id
                    )
            if links_lots:
                listing_id = await conn.fetchval(_INSERT_LISTING_SQL, *params, req.harvest_lot_id)
            else:
                listing_id = await conn.fetchval(_INSERT_LISTING_SQL_PRE_V278, *params)
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — DB error is a documented 503
        raise _db_unavailable("إنشاء عرض بيع", e) from e
    return {"listing_id": str(listing_id), "status": "active"}


@router.post("/api/v1/harvest-lots", status_code=201, response_model=HarvestLotSummary)
async def create_harvest_lot(
    req: HarvestLotCreateRequest,
    idem: str | None = Depends(_idem_key),
    user: UserSchema = Depends(require_permission(Permission.FIELD_EDIT)),
):
    """دفعة حصاد + HARVEST_LOT_CREATED؛ قبل انقضاء PHI ⇒ 409 (تجاوز: المالك + سبب)؛ 404/503؛ idempotent."""
    harvest_date = _parse_date(req.harvest_date, "تاريخ الحصاد")
    if harvest_date is None:
        raise HTTPException(status_code=422, detail="تاريخ الحصاد مطلوب (ISO YYYY-MM-DD)")
    lot_id = "hl_" + _uuid.uuid4().hex[:16]
    try:
        async with tenant_connection(user) as conn:
            await check_lot_write(conn, user, field_id=req.field_id)

            async def _work():
                await _assert_field_in_tenant(conn, req.field_id)  # 404 لو الحقل ليس للمستأجِر
                if req.season_id is not None:
                    ok = await conn.fetchval(
                        "SELECT 1 FROM seasons WHERE season_id = $1 AND field_id = $2",
                        req.season_id,
                        req.field_id,
                    )
                    if not ok:
                        raise HTTPException(status_code=404, detail="الموسم غير موجود لهذا الحقل")
                from api.field_context import harvest_lot_phi_check  # بوّابة PHI

                phi = await harvest_lot_phi_check(conn, user, req, harvest_date)
                async with conn.transaction():
                    await conn.execute(
                        """INSERT INTO harvest_lots
                           (harvest_lot_id, tenant_id, field_id, season_id, crop,
                            harvest_date, quantity_kg, moisture_pct, quality_grade, notes_ar)
                           VALUES ($1, $2::uuid, $3, $4, $5, $6, $7, $8, $9, $10)""",
                        lot_id,
                        str(user.tenant_id),
                        req.field_id,
                        req.season_id,
                        req.crop,
                        harvest_date,
                        req.quantity_kg,
                        req.moisture_pct,
                        req.quality_grade,
                        req.notes_ar,
                    )
                    await _emit_domain_event(
                        conn,
                        user,
                        "HARVEST_LOT_CREATED",
                        "harvest_lot",
                        lot_id,
                        {
                            "field_id": req.field_id,
                            "season_id": req.season_id,
                            "quantity_kg": req.quantity_kg,
                            "phi_check": phi,
                        },
                    )
                row = await conn.fetchrow(
                    f"SELECT {_HARVEST_LOT_SELECT} FROM harvest_lots WHERE harvest_lot_id = $1",
                    lot_id,
                )
                # JSON (mode="json") يُخزَّن كنتيجة أمر idempotent ويُعاد حرفيّاً عند الإعادة.
                return {**_row_to_harvest_lot(row).model_dump(mode="json"), "phi_check": phi}

            if idem:
                result = await _idempotent(
                    CommandStore(get_pool(), conn=conn),
                    idem,
                    _work,
                    command_type="harvest_lot.create",
                    actor_id=str(user.user_id),
                    tenant_id=str(user.tenant_id),
                    payload={"harvest_lot_id": lot_id},
                    request_digest=model_digest(req),
                )
                # A cached create response may belong to a prior farm assignment.
                await check_lot_write(conn, user, lot_id=result["harvest_lot_id"])
            else:
                result = await _work()
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        if getattr(
            e, "sqlstate", None
        ) == "55000" and "harvest_season_unavailable_or_sealed" in str(e):
            raise HTTPException(409, "harvest_season_unavailable_or_sealed") from e
        raise _db_unavailable("إنشاء دفعة الحصاد", e) from e
    return result


@router.get("/api/v1/harvest-lots", response_model=list[HarvestLotSummary] | dict[str, Any])
async def list_harvest_lots(
    field_id: str | None = Query(default=None),
    status: str | None = Query(default=None),
    limit: int | None = Query(default=None, ge=1),
    offset: int | None = Query(default=None, ge=0),
    user: UserSchema = Depends(require_permission(Permission.FIELD_VIEW)),
    season_id: str | None = Query(default=None, min_length=1, max_length=50),
    review: Annotated[bool, Query()] = False,
):
    """دفعات حصاد المستأجِر (الأحدث أولاً) — عزل بـRLS + ترشيح حقل/موسم/حالة اختياريّ +
    ترقيم (limit/offset، افتراضيّ أحدث 100). 503 عند تعذّر القاعدة.

    ``review=true`` (مع حقل وموسم): سجلّ الموسم كاملاً لشاشة المصالحة، بكلّ دفعاته ومبيعاته
    وحالة إيصالاتها، ويلزمه أذونات المصالحة نفسها."""
    if review:
        if not field_id or not season_id:
            raise HTTPException(422, "field_and_season_required")
        try:
            async with tenant_connection(user) as conn:
                season = await read_harvest_review(
                    conn, user=user, field_id=field_id, season_id=season_id
                )
            return jsonable_encoder(season)
        except HTTPException:
            raise
        except Exception as exc:  # noqa: BLE001
            raise _db_unavailable("قراءة حصاد الموسم", exc) from exc
    lim, off = _clamp_list_window(limit, offset)
    conds: list[str] = []
    args: list = []
    if field_id is not None:
        args.append(field_id)
        conds.append(f"field_id = ${len(args)}")
    if season_id is not None:
        args.append(season_id)
        conds.append(f"season_id = ${len(args)}")
    if status is not None:
        args.append(status)
        conds.append(f"status = ${len(args)}")
    args.append(lim)
    lim_ph = f"${len(args)}"
    args.append(off)
    off_ph = f"${len(args)}"
    try:
        async with tenant_connection(user) as conn:
            conds.append(await lot_scope(conn, user, args))
            where = " WHERE " + " AND ".join(conds)
            rows = await conn.fetch(
                f"SELECT {_HARVEST_LOT_SELECT} FROM harvest_lots{where} "
                f"ORDER BY harvest_date DESC, harvest_lot_id DESC LIMIT {lim_ph} OFFSET {off_ph}",
                *args,
            )
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise _db_unavailable("قراءة دفعات الحصاد", e) from e
    return [_row_to_harvest_lot(r) for r in rows]


async def _custody_event_json(conn, ev_id) -> dict:
    """حدث مقروء كـJSON (model_dump mode="json") ليُخزَّن كنتيجة أمر idempotent (الأزمنة →
    ISO)؛ response_model يتحقّق منه أوّل مرّة وعند الإعادة."""
    row = await conn.fetchrow(
        f"SELECT {_CUSTODY_EVENT_SELECT} FROM custody_chain_events WHERE custody_event_id = $1",
        ev_id,
    )
    return _row_to_custody_event(row).model_dump(mode="json")


@router.post(
    "/api/v1/harvest-lots/{harvest_lot_id}/custody-events",
    status_code=201,
    response_model=CustodyEventSummary,
)
async def add_custody_event(
    harvest_lot_id: str,
    req: CustodyEventCreateRequest,
    idem: str | None = Depends(_idem_key),
    user: UserSchema = Depends(require_permission(Permission.FIELD_EDIT)),
):
    """يسجّل حدث حيازة (append-only) على دفعة + يحرّك حالتها تطبيقيّاً (status_for_event)
    + content_hash (كلّ حقول العمل، مُطبَّعة) للتدقيق. يُصدِر CUSTODY_EVENT_RECORDED. القفل
    (FOR UPDATE) يُسلسِل التسجيلات المتزامنة على نفس الدفعة. 404 إن لم تكن الدفعة للمستأجِر.
    422 إن خالف الكتلة/الزمن (custody_event_refusal). 503 عند تعذّر القاعدة.
    idempotent: Idempotency-Key (UUID) يمنع تكرار التسجيل عند إعادة الموبايل (offline)؛
    وبلا مفتاح يُعاد الحدث المطابق القائم (نفس البصمة) بدل إدراج نسخة ثانية."""
    from core.engines.harvest_traceability import (
        compute_custody_event_hash,
        custody_event_refusal,
        normalize_quantity_kg,
        status_for_event,
        transition_refusal,
    )

    occurred = _parse_dt(req.occurred_at, "occurred_at")
    quantity = normalize_quantity_kg(req.quantity_kg)  # كما تخزّنها NUMERIC(12,2)
    content_hash = compute_custody_event_hash(
        harvest_lot_id,
        req.event_type,
        occurred,
        handler=req.handler,
        handler_role=req.handler_role,
        location_name=req.location_name,
        quantity_kg=quantity,
        event_details=req.event_details,
    )
    try:
        async with tenant_connection(user) as conn:
            await check_lot_write(conn, user, lot_id=harvest_lot_id)

            async def _work():
                lot = await conn.fetchrow(
                    "SELECT status, quality_grade, quantity_kg, harvest_date FROM harvest_lots "
                    "WHERE harvest_lot_id = $1 FOR UPDATE",
                    harvest_lot_id,
                )
                if lot is None:
                    raise HTTPException(
                        status_code=404, detail="دفعة الحصاد غير موجودة ضمن هذا المستأجِر"
                    )
                if req.event_type == "manufacturing":
                    await check_manufacturing_supply(
                        conn, user, harvest_lot_id, req.event_details, occurred
                    )
                if "scale_ticket" in req.event_details and not await conn.fetchval(
                    "SELECT to_regclass('uq_harvest_scale_ticket') IS NOT NULL"
                ):
                    raise HTTPException(503, "scale_ticket_registry_unavailable")
                # مفتاح طبيعيّ بلا Idempotency-Key: حدث مطابق في كلّ حقوله موجود ⇒ نُعيده
                # (إعادة إرسال) قبل أيّ فحص — وإلّا لرفضت فحوص الكتلة/الزمن الإعادة نفسها.
                ev_id = await conn.fetchval(
                    "SELECT custody_event_id FROM custody_chain_events WHERE harvest_lot_id = $1 "
                    "AND content_hash = $2 ORDER BY custody_event_id LIMIT 1",
                    harvest_lot_id,
                    content_hash,
                )
                if ev_id is not None:
                    return await _custody_event_json(conn, ev_id)
                if req.event_type == "harvest":
                    if await conn.fetchval(
                        "SELECT 1 FROM custody_chain_events WHERE harvest_lot_id=$1 AND event_type='harvest' LIMIT 1",
                        harvest_lot_id,
                    ):
                        raise HTTPException(409, "duplicate_weighing")
                    if quantity is None or quantity <= 0 or quantity != lot["quantity_kg"]:
                        raise HTTPException(422, "matching_weighed_harvest_required")
                status = lot["status"]
                sale = req.event_type == "sales"
                if (sale or status != "sold") and await _quality_refused(conn, harvest_lot_id, lot):
                    status = "rejected"
                refusal = transition_refusal(
                    req.event_type,
                    status,
                    quality_grade=lot["quality_grade"],
                    event_details=req.event_details,
                )
                if refusal is not None:
                    raise HTTPException(status_code=409, detail=refusal)
                prior = await conn.fetchrow(
                    "SELECT max(occurred_at) AS last_at, COALESCE(sum(quantity_kg) "
                    "FILTER (WHERE event_type IN ('sales','manufacturing')), 0) AS outgoing_kg "
                    "FROM custody_chain_events WHERE harvest_lot_id = $1",
                    harvest_lot_id,
                )
                reserved_kg, listing_id = await _listing_reservation(
                    conn, harvest_lot_id, req.event_type, req.event_details
                )
                invalid = custody_event_refusal(
                    event_type=req.event_type,
                    occurred_at=occurred,
                    quantity_kg=quantity,
                    lot_quantity_kg=lot["quantity_kg"],
                    harvest_date=lot["harvest_date"],
                    last_occurred_at=prior["last_at"] if prior else None,
                    outgoing_kg_so_far=prior["outgoing_kg"] if prior else 0,
                    reserved_kg=reserved_kg,
                )
                if invalid is not None:
                    raise HTTPException(status_code=422, detail=invalid)
                new_status = status_for_event(req.event_type, status, req.event_details)
                if req.event_type in ("sales", "manufacturing"):
                    if not quantity or quantity <= 0:
                        raise HTTPException(422, "positive_sale_quantity_required")
                    # Selling one delivery leaves the unsold balance available for later sale.
                    if quantity + prior["outgoing_kg"] < lot["quantity_kg"]:
                        new_status = lot["status"]
                async with conn.transaction():
                    ev_id = await conn.fetchval(
                        """INSERT INTO custody_chain_events
                           (tenant_id, harvest_lot_id, event_type, handler, handler_role,
                            location_name, quantity_kg, event_details, occurred_at, content_hash)
                           VALUES ($1::uuid, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10)
                           RETURNING custody_event_id""",
                        str(user.tenant_id),
                        harvest_lot_id,
                        req.event_type,
                        req.handler,
                        req.handler_role,
                        req.location_name,
                        quantity,
                        _json.dumps(req.event_details),
                        occurred,
                        content_hash,
                    )
                    if listing_id is not None:
                        # Keep a partial listing's remainder reserved; a larger sale is refused.
                        matched = await conn.fetchval(
                            """UPDATE market_sales_listings
                                  SET status=CASE WHEN quantity_kg=$3 THEN 'sold' ELSE 'active' END,
                                      sold_at=CASE WHEN quantity_kg=$3 THEN now() ELSE sold_at END,
                                      quantity_kg=CASE WHEN quantity_kg=$3 THEN quantity_kg
                                                       ELSE quantity_kg-$3 END
                                WHERE listing_id=$1::uuid AND harvest_lot_id=$2 AND status='active'
                                  AND quantity_kg >= $3 RETURNING listing_id""",
                            listing_id,
                            harvest_lot_id,
                            quantity,
                        )
                        if not matched:
                            raise HTTPException(409, "listing_sale_quantity_conflict")
                    if new_status != lot["status"]:
                        await conn.execute(
                            "UPDATE harvest_lots SET status = $1 WHERE harvest_lot_id = $2",
                            new_status,
                            harvest_lot_id,
                        )
                    if new_status == "rejected" and await _listings_link_lots(conn):
                        # Offers made before the refusal leave the market with it.
                        await conn.execute(
                            "UPDATE market_sales_listings SET status='withdrawn', updated_at=now() "
                            "WHERE harvest_lot_id = $1 AND status = 'active'",
                            harvest_lot_id,
                        )
                    await _emit_domain_event(
                        conn,
                        user,
                        "CUSTODY_EVENT_RECORDED",
                        "harvest_lot",
                        harvest_lot_id,
                        {
                            "event_type": req.event_type,
                            "custody_event_id": ev_id,
                            "new_status": new_status,
                        },
                    )
                return await _custody_event_json(conn, ev_id)

            # idempotent عند توفّر مفتاح (إعادة الموبايل لا تُكرّر)؛ وإلّا تنفيذ عاديّ.
            if idem:
                result = await _idempotent(
                    CommandStore(get_pool(), conn=conn),
                    idem,
                    _work,
                    command_type="custody.event.add",
                    actor_id=str(user.user_id),
                    tenant_id=str(user.tenant_id),
                    payload={"harvest_lot_id": harvest_lot_id},
                    request_digest=model_digest(req, harvest_lot_id),
                )
            else:
                result = await _work()
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        if getattr(e, "sqlstate", None) == "23505":
            if e.constraint_name == "uq_harvest_scale_ticket":
                raise HTTPException(409, "duplicate_scale_ticket") from e
            if e.constraint_name in {"uq_manufacturing_batch", "uq_manufacturing_output"}:
                raise HTTPException(409, "duplicate_manufacturing_batch") from e
        if getattr(e, "sqlstate", None) == "55000" and "harvest_seal_immutable" in str(e):
            raise HTTPException(409, "harvest_seal_immutable") from e
        raise _db_unavailable("تسجيل حدث الحيازة", e) from e
    return result


@router.get("/api/v1/harvest-lots/{harvest_lot_id}/traceability")
async def get_traceability(
    harvest_lot_id: str,
    user: UserSchema = Depends(require_permission(Permission.FIELD_VIEW)),
):
    """الأثر الكامل لدفعة: الدفعة + سلسلة الحيازة مرتّبة + المنشأ + تقييم الاكتمال
    (incomplete_reasons) + إعادة حساب البصمات (hash_verified/hash_status لكلّ حدث وإجماليّاً)
    — دالّة نقيّة assemble_traceability. 404 إن لم تكن الدفعة للمستأجِر. 503 عند تعذّر القاعدة."""
    from core.engines.harvest_traceability import assemble_traceability

    try:
        async with tenant_connection(user) as conn:
            args = [harvest_lot_id]
            scope = await lot_scope(conn, user, args)
            lot_row = await conn.fetchrow(
                f"SELECT {_HARVEST_LOT_SELECT} FROM harvest_lots WHERE harvest_lot_id = $1 AND {scope}",
                *args,
            )
            if lot_row is None:
                raise HTTPException(
                    status_code=404, detail="دفعة الحصاد غير موجودة ضمن هذا المستأجِر"
                )
            ev_rows = await conn.fetch(
                f"SELECT {_CUSTODY_EVENT_SELECT} FROM custody_chain_events "
                "WHERE harvest_lot_id = $1 ORDER BY occurred_at ASC, custody_event_id ASC",
                harvest_lot_id,
            )
            field_row = await conn.fetchrow(
                "SELECT field_id, name, area_ha FROM fields WHERE field_id = $1",
                lot_row["field_id"],
            )
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001
        raise _db_unavailable("قراءة أثر الدفعة", e) from e
    lot = _row_to_harvest_lot(lot_row).model_dump()
    chain = [_row_to_custody_event(r).model_dump() for r in ev_rows]
    origin: dict = {}
    if field_row is not None:
        origin = {
            "field_id": field_row["field_id"],
            "field_name": field_row["name"],
            "area_ha": float(field_row["area_ha"]) if field_row["area_ha"] is not None else None,
        }
    return assemble_traceability(lot, chain, origin)


@router.post("/api/v1/fields/{field_id}/seasons/{season_id}/harvest-reconciliation")
async def reconcile_field_harvest(
    field_id: str,
    season_id: str,
    req: HarvestReconciliationRequest,
    user: UserSchema = Depends(require_permission(Permission.FINANCE_MANAGE)),
    _field_actor: UserSchema = Depends(require_permission(Permission.FIELD_EDIT)),
    _outcome_actor: UserSchema = Depends(require_permission(Permission.RECOMMENDATION_REQUEST)),
    _analytics_actor: UserSchema = Depends(require_permission(Permission.ANALYTICS_VIEW)),
):
    """Seal the final weighed lot set; explicitly recognize or reverse evidenced sales only.

    The same reviewed area and lot set may be submitted again for later sales. The seal,
    underlying custody event and unique receipt line provide durable idempotency.
    """
    try:
        async with tenant_connection(user) as conn:
            return await reconcile_harvest(
                conn, user=user, field_id=field_id, season_id=season_id, req=req
            )
    except HTTPException:
        raise
    except Exception as exc:
        if getattr(exc, "sqlstate", None) in ("23505", "55000"):
            raise HTTPException(409, "harvest_reconciliation_conflict") from exc
        raise _db_unavailable("مصالحة حصاد الموسم", exc) from exc
