"""api/routers/harvest_traceability.py — تتبّع سلسلة الإمداد (farm-to-market) — v65.

دفعات الحصاد (harvest_lots) + سلسلة الحيازة append-only (custody_chain_events).
يكمّل input-traceability (تتبّع مدخلات الحقل) بالتتبّع من الحصاد إلى السوق. المنطق
النقيّ في core/engines/harvest_traceability؛ هنا المسارات + القاعدة (العزل عبر
tenant_connection/RLS). النماذج مركزيّة في api.main كبقيّة الميزات.

الكتابات (إنشاء الدفعة + تسجيل حدث الحيازة) مغلَّفة بـidempotency عبر Idempotency-Key
(إعادة الموبايل offline لا تُكرّر) — نفس نمط create_season/create_activity.
"""

from __future__ import annotations

import json as _json
import uuid as _uuid
from datetime import datetime

from core.authorization import Permission
from core.canonical_schemas import UserSchema
from fastapi import APIRouter, Depends, HTTPException, Query

from api.command_store import CommandStore
from api.harvest_models import (
    _CUSTODY_EVENT_SELECT,
    _HARVEST_LOT_SELECT,
    CustodyEventCreateRequest,
    CustodyEventSummary,
    HarvestLotCreateRequest,
    HarvestLotSummary,
    _row_to_custody_event,
    _row_to_harvest_lot,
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
    if event_type != "sales":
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
            "SELECT 1 FROM market_sales_listings WHERE listing_id = $1::uuid "
            "AND harvest_lot_id = $2 AND status = 'active'",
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
            else:
                result = await _work()
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — خطأ DB ⇒ 503 موثَّق
        raise _db_unavailable("إنشاء دفعة الحصاد", e) from e
    return result


@router.get("/api/v1/harvest-lots", response_model=list[HarvestLotSummary])
async def list_harvest_lots(
    field_id: str | None = Query(default=None),
    status: str | None = Query(default=None),
    limit: int | None = Query(default=None, ge=1),
    offset: int | None = Query(default=None, ge=0),
    user: UserSchema = Depends(require_permission(Permission.FIELD_VIEW)),
    season_id: str | None = Query(default=None, min_length=1, max_length=50),
):
    """دفعات حصاد المستأجِر (الأحدث أولاً) — عزل بـRLS + ترشيح حقل/موسم/حالة اختياريّ +
    ترقيم (limit/offset، افتراضيّ أحدث 100). 503 عند تعذّر القاعدة."""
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
    where = (" WHERE " + " AND ".join(conds)) if conds else ""
    args.append(lim)
    lim_ph = f"${len(args)}"
    args.append(off)
    off_ph = f"${len(args)}"
    try:
        async with tenant_connection(user) as conn:
            rows = await conn.fetch(
                f"SELECT {_HARVEST_LOT_SELECT} FROM harvest_lots{where} "
                f"ORDER BY harvest_date DESC, harvest_lot_id DESC LIMIT {lim_ph} OFFSET {off_ph}",
                *args,
            )
    except Exception as e:  # noqa: BLE001
        raise _db_unavailable("قراءة دفعات الحصاد", e) from e
    return [_row_to_harvest_lot(r) for r in rows]


@router.get("/api/v1/harvest-lots/{harvest_lot_id}", response_model=HarvestLotSummary)
async def get_harvest_lot(
    harvest_lot_id: str,
    user: UserSchema = Depends(require_permission(Permission.FIELD_VIEW)),
):
    """تفاصيل دفعة (RLS). 404 إن لم تكن للمستأجِر. 503 عند تعذّر القاعدة."""
    try:
        async with tenant_connection(user) as conn:
            row = await conn.fetchrow(
                f"SELECT {_HARVEST_LOT_SELECT} FROM harvest_lots WHERE harvest_lot_id = $1",
                harvest_lot_id,
            )
    except Exception as e:  # noqa: BLE001
        raise _db_unavailable("قراءة دفعة الحصاد", e) from e
    if row is None:
        raise HTTPException(status_code=404, detail="دفعة الحصاد غير موجودة ضمن هذا المستأجِر")
    return _row_to_harvest_lot(row)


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
                refusal = transition_refusal(
                    req.event_type,
                    lot["status"],
                    quality_grade=lot["quality_grade"],
                    event_details=req.event_details,
                )
                if refusal is not None:
                    raise HTTPException(status_code=409, detail=refusal)
                prior = await conn.fetchrow(
                    "SELECT max(occurred_at) AS last_at, COALESCE(sum(quantity_kg) "
                    "FILTER (WHERE event_type = 'sales'), 0) AS outgoing_kg "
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
                new_status = status_for_event(req.event_type, lot["status"], req.event_details)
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
                    if (
                        listing_id is not None
                    ):  # the sale fulfils this listing: its reservation ends
                        await conn.execute(
                            "UPDATE market_sales_listings SET status = 'sold', sold_at = now() "
                            "WHERE listing_id = $1::uuid AND harvest_lot_id = $2 AND status = 'active'",
                            listing_id,
                            harvest_lot_id,
                        )
                    if new_status != lot["status"]:
                        await conn.execute(
                            "UPDATE harvest_lots SET status = $1 WHERE harvest_lot_id = $2",
                            new_status,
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
            lot_row = await conn.fetchrow(
                f"SELECT {_HARVEST_LOT_SELECT} FROM harvest_lots WHERE harvest_lot_id = $1",
                harvest_lot_id,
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
