#!/usr/bin/env python3
"""
SAHOOL v9.1 — Market MCP Server (FIXED)
"""

from __future__ import annotations

import asyncio
import json
import logging
import math
import os
import uuid
from contextlib import asynccontextmanager
from datetime import date, datetime, timedelta
from decimal import Decimal

import asyncpg
import market_db_authz  # FIX(أمان): تفويض ملكيّة field/batch (fail-closed)
from fastapi import Depends, FastAPI, HTTPException, Request
from fastapi.security import HTTPBearer
from jwt.exceptions import InvalidTokenError
from pydantic import BaseModel, Field
from shared.oauth_middleware import (  # FIX(أمان): حارس نطاق لنقاط MCP
    access_token_key,
    require_issuer,
    require_scope,
    require_tenant,
)
from shared.streamable_http import StreamableHTTPTransport

from shared.security.access_tokens import decode_access_token

logger = logging.getLogger("market-mcp")
logging.basicConfig(
    level=logging.INFO, format='{"time":"%(asctime)s","svc":"market-mcp","msg":"%(message)s"}'
)

DATABASE_URL = os.getenv("DATABASE_URL", "")
ERP_BRIDGE_URL = os.getenv("ERP_BRIDGE_URL") or os.getenv("ODOO_BRIDGE_URL", "http://sahool-erp-bridge:8126")  # fmt: skip
# Legacy constant kept for existing call sites; it now points at the generic ERP bridge.
ODOO_BRIDGE_URL = ERP_BRIDGE_URL
SAHOOL_API_URL = os.getenv("SAHOOL_API_URL", "http://sahool-auth:8000")

_pool: asyncpg.Pool | None = None
security = HTTPBearer(auto_error=False)


def verify_token(token: str) -> dict:
    """REST-route verification on the same key/issuer/tenant policy as ``require_scope``.

    S1: كان يفكّ بـHS256/``JWT_SECRET`` دائماً فيقبل توكناً HS256 حتى مع RS256 مُفعَّل.
    الآن الخوارزميّة والمفتاح من إعداد الخادم وحده (``access_token_key``)، والمستأجِر من التوكن.
    """
    key, algorithm = access_token_key()
    try:
        payload = decode_access_token(token, key, algorithm=algorithm, site="mcp.market")
    except InvalidTokenError as e:
        raise HTTPException(401, "Invalid token") from e
    require_issuer(payload)
    require_tenant(payload)
    return payload


async def get_pool() -> asyncpg.Pool:
    # The lifespan is the only owner: it creates the pool whenever DATABASE_URL is set (and
    # refuses to start otherwise) and closes it on shutdown. No lazy fallback, so a caller
    # racing shutdown gets 503 instead of opening a second pool that nothing closes.
    if _pool is None:
        raise HTTPException(503, "Database not configured")
    return _pool


@asynccontextmanager
async def tenant_connection(tenant_id: str | None):
    """Keep the transaction-local tenant GUC alive for the complete DB operation."""
    pool = await get_pool()
    async with pool.acquire() as conn:
        async with conn.transaction():
            await conn.execute(
                "SELECT set_config('app.current_tenant', $1, true)",
                str(tenant_id) if tenant_id else "",
            )
            yield conn


@asynccontextmanager
async def lifespan(app: FastAPI):
    global _pool
    if DATABASE_URL:
        # RESTART-POLICY-BYPASSES-DEPENDS-ON-HEALTH-01: إعادة restart لا تنتظر Postgres.
        # استيرادٌ متأخّر كـdb_role_guard: shared في المستودع تظلّله services/mcp_servers/shared.
        from shared.startup_retry import retry_startup_connect

        _pool = await retry_startup_connect(
            asyncpg.create_pool, DATABASE_URL, min_size=1, max_size=5
        )
        logger.info("✅ Market MCP DB connected")
        # FINDING-001: ارفض الإقلاع إن تجاوز دور الاتّصال RLS (fail-closed افتراضيّاً).
        from shared.db_role_guard import assert_db_role_rls_safe

        await assert_db_role_rls_safe(_pool, service="market-mcp")
    else:
        logger.warning("DATABASE_URL not set — running in demo mode")
    logger.info("📦 Market MCP ready")
    try:
        yield
    finally:
        pool, _pool = _pool, None
        if pool is not None:
            await _close_pool_bounded(pool)


_POOL_CLOSE_TIMEOUT_SECONDS = 5.0


async def _close_pool_bounded(pool) -> None:
    """Close within a bound; on timeout, error or cancel terminate so no backend stays open.

    Local rather than shared.pool_shutdown: outside the merged image services/mcp_servers/shared
    shadows the repo-root shared package, so the shutdown path would only import in the image.
    """
    try:
        await asyncio.wait_for(pool.close(), timeout=_POOL_CLOSE_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        pool.terminate()
        raise
    except Exception as exc:  # noqa: BLE001 — timeout or close failure
        logger.warning("Market MCP pool close failed (%s); terminating", type(exc).__name__)
        pool.terminate()


app = FastAPI(title="SAHOOL Market MCP", version="9.1.0", lifespan=lifespan)
# ✅ OTEL
try:
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(app)
except ImportError:
    logger.debug("OTEL غير مثبّت (اختياري)")


def record_to_dict(record) -> dict:
    """Convert asyncpg Record to JSON-serializable dict.
    Handles: UUID, Decimal, datetime, date objects.
    """
    import uuid

    d = dict(record)
    for k, v in d.items():
        if isinstance(v, Decimal):
            d[k] = float(v)
        elif isinstance(v, datetime):
            d[k] = v.isoformat()
        elif isinstance(v, date):
            d[k] = v.isoformat()
        elif isinstance(v, uuid.UUID):
            d[k] = str(v)
    return d


async def _get_current_user(request: Request):
    auth = request.headers.get("Authorization", "")
    if not auth.startswith("Bearer "):
        raise HTTPException(401, "Bearer token required")
    return verify_token(auth[7:])


def _require_market_write(user: dict) -> None:
    """Writes and spending need ``market:write`` (or ``admin``) on every surface."""
    scope = user.get("scope")
    scopes = scope.split() if isinstance(scope, str) else []
    if not ("market:write" in scopes or "admin" in scopes):
        raise HTTPException(403, "scope 'market:write' required for write operations")


def _auto_approve_threshold_usd() -> float:
    """Auto-approval ceiling from server configuration only, never from the caller.

    An unparsable, negative or non-finite value disables auto-approval.
    """
    try:
        value = float(os.getenv("MARKET_AUTO_APPROVE_BELOW_USD", "500"))
    except ValueError:
        return 0.0
    return value if math.isfinite(value) and value >= 0 else 0.0


def _positive_finite(value) -> float | None:
    try:
        number = float(value)
    except (TypeError, ValueError):
        return None
    return number if math.isfinite(number) and number > 0 else None


def _require_positive_finite(value, name: str) -> float:
    """A quantity/price the server persists: finite and > 0, else 422 before any write.

    ``float()`` alone accepted negative, zero, NaN and ±inf (MCP-MARKET-SALES-NEGATIVE-VALUES-01);
    a bool is not a number here either.
    """
    number = None if isinstance(value, bool) else _positive_finite(value)
    if number is None:
        raise HTTPException(422, f"{name} must be a positive finite number")
    return number


# ── Tool Implementations ───────────────────────────────────────


async def tool_search_products(args: dict) -> dict:
    tenant_id = args.get("tenant_id")
    query = args.get("query", "")
    category = args.get("category")
    supplier_id = args.get("supplier_id")
    max_price = args.get("max_price_usd")
    in_stock = args.get("in_stock_only", True)
    limit = min(args.get("limit", 20), 100)
    conditions = ["1=1"]
    params = []
    if query:
        params.append(f"%{query}%")
        conditions.append(
            f"(product_name ILIKE ${len(params)} OR product_name_ar ILIKE ${len(params)} OR sku ILIKE ${len(params)})"
        )
    if category:
        params.append(category)
        conditions.append(f"category = ${len(params)}")
    if supplier_id:
        supplier_id = _canonical_uuid(supplier_id)
        if supplier_id is None:
            return {"products": [], "count": 0}  # DT-06: no product has a non-UUID supplier
        params.append(supplier_id)
        conditions.append(f"supplier_id = ${len(params)}::uuid")
    if max_price is not None:
        params.append(max_price)
        conditions.append(f"unit_price_usd <= ${len(params)}")
    if in_stock:
        conditions.append("stock_qty > 0")
    where_clause = " AND ".join(conditions)
    sql = f"""
        SELECT p.*, s.name as supplier_name, s.rating as supplier_rating, s.country as supplier_country
        FROM market_products p
        LEFT JOIN market_suppliers s ON p.supplier_id = s.supplier_id
        WHERE {where_clause}
        ORDER BY p.featured DESC, p.unit_price_usd ASC
        LIMIT ${len(params) + 1}
    """
    params.append(limit)
    async with tenant_connection(tenant_id) as conn:
        rows = await conn.fetch(sql, *params)
    return {"products": [record_to_dict(r) for r in rows], "count": len(rows)}


def _canonical_uuid(value) -> str | None:
    """The canonical text of a UUID, or None. ``uuid.UUID`` also accepts ``{...}`` and
    ``urn:uuid:...``, which asyncpg's ``$1::uuid`` rejects, so the canonical form is bound."""
    try:
        return str(uuid.UUID(str(value)))
    except (TypeError, ValueError):
        return None


async def tool_get_supplier(args: dict) -> dict:
    tenant_id = args.get("tenant_id")
    sid = args.get("supplier_id")
    sname = args.get("supplier_name")
    if not sid and not sname:
        raise HTTPException(400, "supplier_id or supplier_name required")
    if sid:
        sid = _canonical_uuid(sid)
        if sid is None:
            # DT-06: a non-UUID id reached `$1::uuid` and asyncpg raised ⇒ 500. No row matches.
            return {"supplier": None, "products": []}
    async with tenant_connection(tenant_id) as conn:
        if sid:
            row = await conn.fetchrow(
                "SELECT * FROM market_suppliers WHERE supplier_id=$1::uuid", sid
            )
        else:
            row = await conn.fetchrow(
                "SELECT * FROM market_suppliers WHERE name ILIKE $1", f"%{sname}%"
            )
        if not row:
            return {"supplier": None, "products": []}
        products = await conn.fetch(
            "SELECT product_id, product_name, product_name_ar, category, unit_price_usd, stock_qty, currency FROM market_products WHERE supplier_id=$1::uuid AND active=true",
            str(row["supplier_id"]),
        )
    return {
        "supplier": record_to_dict(row),
        "products": [record_to_dict(p) for p in products],
        "product_count": len(products),
    }


async def tool_create_procurement(args: dict) -> dict:
    tenant_id = args["tenant_id"]
    field_id = args.get("field_id")
    items = args["items"]
    delivery_date = args.get("delivery_date")
    notes = args.get("notes", "")
    # The threshold is server policy. A caller-supplied auto_approve_below_usd is
    # ignored: it let the requester approve its own order of any size.
    auto_approve = _auto_approve_threshold_usd()
    # Every item must order a positive, finite quantity (a negative/zero/NaN/inf quantity was
    # persisted as-is). The price keeps its own contract below: a missing or unusable price
    # makes the order unpriced, so it waits for approval rather than being refused.
    for it in items:
        _require_positive_finite(it.get("quantity"), "quantity")
    # Review of #1764: product_id is a UUID column (migrations/v229_market_mcp_schema.sql:66)
    # and a non-UUID value reached `$3::uuid`, where asyncpg raised (500). Refused before any
    # write; an accepted id is bound in canonical form (asyncpg rejects `{...}`/`urn:uuid:`).
    product_ids: list[str | None] = []
    for it in items:
        raw_product_id = it.get("product_id")
        # Only an absent id (None or "") binds NULL; any other value, falsy ones included
        # (0, False), must be a UUID.
        absent = raw_product_id is None or raw_product_id == ""
        product_id = None if absent else _canonical_uuid(raw_product_id)
        if not absent and product_id is None:
            raise HTTPException(422, "product_id must be a UUID")
        product_ids.append(product_id)
    # field_id is NOT a UUID: VARCHAR(50) REFERENCES fields(field_id), and fields.field_id is
    # a text id (v229_market_mcp_schema.sql:51, v9_foundation.sql:61). A non-text or longer
    # value cannot name a field and raised in asyncpg (500); refuse it before any query.
    if field_id not in (None, "") and (not isinstance(field_id, str) or len(field_id) > 50):
        raise HTTPException(422, "field_id must be a field identifier of at most 50 characters")
    # FIX(أمان IDOR): إن مُرِّر field_id، أثبت أنّه يخصّ مستأجِر الأمر قبل ربطه.
    # المصدر الموثوق: دالّة SECURITY DEFINER sahool_field_owner_tenant (تتجاوز RLS
    # على fields). fail-closed: قاعدة مُهيّأة وتعذّر الإثبات ⇒ 503؛ مالك ≠ مستأجِر
    # ⇒ 403. بلا قاعدة (DB-less/CI) ⇒ owner=None ⇒ لا حجب (CI أخضر).
    if field_id:
        try:
            owner = await market_db_authz.field_owner_tenant(str(field_id))
        except market_db_authz.OwnerLookupUnavailable as e:
            raise HTTPException(503, "تعذّر إثبات ملكيّة الحقل — أعد المحاولة لاحقاً") from e
        if owner is not None and owner != str(tenant_id):
            raise HTTPException(403, "الحقل لا يخصّ مستأجِرك")
    # An item without a positive, finite quantity and price has no known cost, so
    # the order total is not known either: such an order always waits for approval
    # (a missing price used to count as 0 and let the order auto-approve).
    total_estimated = 0.0
    fully_priced = bool(items)
    for it in items:
        qty = _positive_finite(it.get("quantity"))
        price = _positive_finite(it.get("max_unit_price_usd"))
        if qty is None or price is None:
            fully_priced = False
            continue
        total_estimated += qty * price
    auto_approved = fully_priced and total_estimated <= auto_approve
    async with tenant_connection(tenant_id) as conn:
        order_id = await conn.fetchval(
            """INSERT INTO market_procurement_orders
                (tenant_id, field_id, status, total_estimated_usd, delivery_date, notes, auto_approve_threshold)
                VALUES ($1::uuid, $2, $3, $4, $5, $6, $7)
                RETURNING order_id""",
            tenant_id,
            field_id,
            "draft",
            total_estimated,
            delivery_date,
            notes,
            auto_approve,
        )
        for it, product_id in zip(items, product_ids, strict=True):
            await conn.execute(
                """INSERT INTO market_procurement_items
                    (tenant_id, order_id, product_id, product_name, quantity, unit,
                     max_unit_price_usd, notes)
                    VALUES ($1::uuid, $2::uuid, $3::uuid, $4, $5, $6, $7, $8)""",
                tenant_id,
                order_id,
                product_id,
                it["product_name"],
                float(it["quantity"]),
                it.get("unit", "kg"),
                # Unusable price (missing, ≤0, NaN, ±inf, non-numeric) is stored as 0 — the
                # column's own "unpriced" value (v229: NOT NULL DEFAULT 0, CHECK >= 0) — and the
                # order already waits for approval above. float() persisted NaN/inf, a negative
                # hit the CHECK as a 500, and "abc" raised before the insert.
                _positive_finite(it.get("max_unit_price_usd")) or 0.0,
                it.get("notes", ""),
            )
        if auto_approved:
            new_status = "approved"
            await conn.execute(
                "UPDATE market_procurement_orders SET status=$1, approved_at=NOW() WHERE order_id=$2",
                new_status,
                order_id,
            )
        else:
            new_status = "pending_approval"
            await conn.execute(
                "UPDATE market_procurement_orders SET status=$1 WHERE order_id=$2",
                new_status,
                order_id,
            )
    return {
        "order_id": str(order_id),
        "status": new_status,
        "total_estimated_usd": round(total_estimated, 2),
        "item_count": len(items),
        "auto_approved": auto_approved,
        "message": "Order created."
        + (" Auto-approved (below threshold)." if auto_approved else " Awaiting approval."),
    }


async def tool_get_procurement_status(args: dict) -> dict:
    tenant_id = args.get("tenant_id")
    order_id = _canonical_uuid(args["order_id"])
    if order_id is None:
        raise HTTPException(404, "Order not found")  # DT-06: was 500 from `$1::uuid`
    async with tenant_connection(tenant_id) as conn:
        row = await conn.fetchrow(
            "SELECT * FROM market_procurement_orders WHERE order_id=$1::uuid", order_id
        )
        if not row:
            raise HTTPException(404, "Order not found")
        items = await conn.fetch(
            "SELECT * FROM market_procurement_items WHERE order_id=$1::uuid", order_id
        )
    result = record_to_dict(row)
    result["items"] = [record_to_dict(i) for i in items]
    return result


# v278 adds market_sales_listings.harvest_lot_id; code and schema ship separately. Until it is
# applied a listing is stored without the column and cannot name a lot (503, not a silent drop).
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


_INSERT_LISTING_SQL = (
    "INSERT INTO market_sales_listings (tenant_id, batch_id, crop_type, quantity_kg, "
    "price_per_kg_usd, quality_grade, certifications, available_from, available_until, "
    "pickup_location, notes, status, harvest_lot_id) "
    "VALUES ($1::uuid, $2::uuid, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12, $13) "
    "RETURNING listing_id"
)
_INSERT_LISTING_SQL_PRE_V278 = (
    "INSERT INTO market_sales_listings (tenant_id, batch_id, crop_type, quantity_kg, "
    "price_per_kg_usd, quality_grade, certifications, available_from, available_until, "
    "pickup_location, notes, status) "
    "VALUES ($1::uuid, $2::uuid, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12) "
    "RETURNING listing_id"
)


async def _reserve_from_harvest_lot(conn, harvest_lot_id: str, qty: float) -> None:
    """A listing that names a harvest lot may only offer what the lot still holds (v278).

    Remainder = lot quantity - custody sales recorded - quantity of the tenant's active listings
    on the lot. The lot row is locked FOR UPDATE, the same lock the platform takes before a custody
    sale, so two listings (or a listing and a sale) cannot both pass on the same remainder. RLS on
    harvest_lots makes another tenant's lot invisible: it answers 404 like a missing one.

    Listings never leave 'active' in this contract (there is no sell or close path yet), so an
    active listing keeps its reservation even after the produce is recorded as sold in the custody
    chain. That over-reserves (a refusal too many), never oversells.
    """
    lot = await conn.fetchrow(
        "SELECT quantity_kg, status FROM harvest_lots WHERE harvest_lot_id = $1 FOR UPDATE",
        harvest_lot_id,
    )
    if lot is None:
        raise HTTPException(404, "دفعة الحصاد غير موجودة ضمن هذا المستأجِر")
    if lot["status"] in ("sold", "rejected"):
        raise HTTPException(409, f"دفعة الحصاد في حالة {lot['status']} — لا تُعرَض للبيع")
    sold = await conn.fetchval(
        "SELECT COALESCE(sum(quantity_kg), 0) FROM custody_chain_events "
        "WHERE harvest_lot_id = $1 AND event_type = 'sales'",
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


async def tool_create_sales_listing(args: dict) -> dict:
    tenant_id = args["tenant_id"]
    batch_id = args.get("batch_id")
    harvest_lot_id = (str(args.get("harvest_lot_id") or "").strip()) or None
    if harvest_lot_id is not None and len(harvest_lot_id) > 50:
        raise HTTPException(422, "harvest_lot_id أطول من 50 حرفاً")
    crop = args["crop_type"]
    # A listing sells a positive quantity at a positive price: negative/zero/NaN/inf were stored
    # and fed total_value_usd and the market stats (MCP-MARKET-SALES-NEGATIVE-VALUES-01). No free
    # or donation listing exists in this contract, so a 0 price is a missing price, not a sale.
    qty = _require_positive_finite(args.get("quantity_kg"), "quantity_kg")
    price = _require_positive_finite(args.get("price_per_kg_usd"), "price_per_kg_usd")
    # بلا درجة مُعلَنة ⇒ "ungraded" لا "A": لا تُنسَب جودة لم يُثبتها فحص. (افتراض العمود
    # في القاعدة يبقى 'A' بلا migration، لكنّ الكود يمرّر القيمة دائماً فلا يُبلَغ.)
    grade = args.get("quality_grade") or "ungraded"
    certs = args.get("certifications", [])
    from_date = args.get("available_from")
    until_date = args.get("available_until")
    pickup = args.get("pickup_location", "")
    notes = args.get("notes", "")
    # FIX(أمان IDOR): إن مُرِّر batch_id، أثبت أنّه مرئيّ/مملوك تحت RLS لمستأجِر
    # العرض (جدول inventory_batches مُعزَّل لكلّ مستأجِر). fail-closed: قاعدة مُهيّأة
    # ولا صفّ مرئيّ ⇒ 403/404؛ تعذّر الإثبات ⇒ 503. بلا قاعدة (DB-less/CI) ⇒
    # None ⇒ لا حجب (CI أخضر).
    # batch_id غير UUID ⇒ 422 صريحة دائماً (العمود UUID — كان 500 من ::uuid). عروض البيع
    # لا تُربط بعدُ بدفعات الحصاد (hl_…) ولا المخزون (bat_…): ليست UUID.
    if batch_id:
        try:
            batch_id = market_db_authz.require_uuid_batch_id(batch_id)
        except market_db_authz.BatchIdNotLinkable as e:
            raise HTTPException(422, str(e)) from e
        try:
            visible = await market_db_authz.batch_visible_under_tenant(str(batch_id), tenant_id)
        except market_db_authz.OwnerLookupUnavailable as e:
            raise HTTPException(503, "تعذّر إثبات ملكيّة الدفعة — أعد المحاولة لاحقاً") from e
        except market_db_authz.BatchIdNotLinkable as e:
            raise HTTPException(422, str(e)) from e
        if visible is False:
            raise HTTPException(403, "الدفعة لا تخصّ مستأجِرك")
    async with tenant_connection(tenant_id) as conn:
        links_lots = await _listings_link_lots(conn)
        if harvest_lot_id is not None:
            if not links_lots:
                raise HTTPException(503, "ربط عروض البيع بدفعات الحصاد ينتظر تطبيق الهجرة v278")
            await _reserve_from_harvest_lot(conn, harvest_lot_id, qty)
        params = [
            tenant_id,
            batch_id if batch_id else None,
            crop,
            qty,
            price,
            grade,
            certs,
            from_date,
            until_date,
            pickup,
            notes,
            "active",
        ]
        if links_lots:
            listing_id = await conn.fetchval(_INSERT_LISTING_SQL, *params, harvest_lot_id)
        else:
            listing_id = await conn.fetchval(_INSERT_LISTING_SQL_PRE_V278, *params)
    return {
        "listing_id": str(listing_id),
        "status": "active",
        "harvest_lot_id": harvest_lot_id,
        "total_value_usd": round(qty * price, 2),  # FIX: كان المفتاح "" فارغاً
        # لا مسار عامّ /trace/{batch_id} في أيّ خدمة (الأثر الوحيد مُصادَق عليه على دفعة
        # حصاد hl_…، وعرض البيع لا يُربط بها بعدُ) — فلا نُصدر رابط QR ميّتاً. يبقى المفتاح
        # None للتوافق مع المستهلكين.
        "qr_trace_url": None,
    }


async def tool_search_sales(args: dict) -> dict:
    tenant_id = args.get("tenant_id")
    crop = args.get("crop_type")
    grade = args.get("quality_grade")
    max_price = args.get("max_price_usd")
    available = args.get("available_now", True)
    limit = min(args.get("limit", 20), 100)
    conditions = ["status = 'active'"]
    params = []
    if crop:
        params.append(f"%{crop}%")
        conditions.append(f"crop_type ILIKE ${len(params)}")
    if grade:
        params.append(grade)
        conditions.append(f"quality_grade = ${len(params)}")
    if max_price is not None:
        params.append(max_price)
        conditions.append(f"price_per_kg_usd <= ${len(params)}")
    if available:
        conditions.append("(available_until IS NULL OR available_until >= CURRENT_DATE)")
        conditions.append("(available_from IS NULL OR available_from <= CURRENT_DATE)")
    where_clause = " AND ".join(conditions)
    sql = f"""
        SELECT * FROM market_sales_listings
        WHERE {where_clause}
        ORDER BY created_at DESC
        LIMIT ${len(params) + 1}
    """
    params.append(limit)
    async with tenant_connection(tenant_id) as conn:
        rows = await conn.fetch(sql, *params)
    return {"listings": [record_to_dict(r) for r in rows], "count": len(rows)}


async def tool_price_history(args: dict) -> dict:
    tenant_id = args.get("tenant_id")
    category = args["category"]
    raw_days = args.get("days", 90)
    # MCP arguments are untyped: int() would truncate 7.5 and read True as 1.
    # isdecimal, not isdigit: "²" is a digit int() cannot read (it raised past the 422).
    if isinstance(raw_days, str) and raw_days.strip().isdecimal():
        raw_days = int(raw_days)
    if isinstance(raw_days, bool) or not isinstance(raw_days, int) or raw_days < 1:
        raise HTTPException(422, "days must be a positive integer")
    days = min(raw_days, 365)
    agg = args.get("aggregation", "weekly")
    trunc = {"daily": "day", "weekly": "week", "monthly": "month"}.get(agg, "week")
    async with tenant_connection(tenant_id) as conn:
        rows = await conn.fetch(
            f"""
            SELECT DATE_TRUNC('{trunc}', recorded_date) as period,
                AVG(price_usd) as avg_price, MIN(price_usd) as min_price,
                MAX(price_usd) as max_price, COUNT(*) as sample_count
            FROM market_price_history
            WHERE category = $1 AND recorded_date >= CURRENT_DATE - $2::interval
            GROUP BY DATE_TRUNC('{trunc}', recorded_date)
            ORDER BY period DESC
            LIMIT 52
            """,
            category,
            # DT-05: asyncpg binds `interval` from a timedelta; the string "90 days" raised
            # DataError on every call (500).
            timedelta(days=days),
        )
    return {
        "category": category,
        "days": days,
        "aggregation": agg,
        "history": [record_to_dict(r) for r in rows],
    }


async def tool_analytics_dashboard(args: dict) -> dict:
    tenant_id = args["tenant_id"]
    async with tenant_connection(tenant_id) as conn:
        proc = await conn.fetchrow(
            """SELECT COUNT(*) as total_orders, SUM(total_estimated_usd) as total_value,
                COUNT(*) FILTER (WHERE status='pending_approval') as pending_count,
                COUNT(*) FILTER (WHERE status='approved') as approved_count
                FROM market_procurement_orders
                WHERE tenant_id=$1::uuid AND created_at >= CURRENT_DATE - INTERVAL '30 days'""",
            tenant_id,
        )
        listings = await conn.fetchrow(
            """SELECT COUNT(*) as active_listings, SUM(quantity_kg) as total_kg_listed,
                SUM(total_value_usd) as total_listed_value
                FROM market_sales_listings
                WHERE tenant_id=$1::uuid AND status='active'""",
            tenant_id,
        )
        inventory = await conn.fetchrow(
            """SELECT COUNT(*) as product_count, SUM(stock_qty * unit_price_usd) as inventory_value_usd
                FROM market_products
                WHERE tenant_id=$1::uuid AND active=true""",
            tenant_id,
        )
        alerts = await conn.fetch(
            """SELECT product_name, category, unit_price_usd,
                    LAG(unit_price_usd) OVER (PARTITION BY product_id ORDER BY updated_at) as prev_price
             FROM market_products
             WHERE tenant_id=$1::uuid AND updated_at >= CURRENT_DATE - INTERVAL '7 days'
             ORDER BY updated_at DESC
             LIMIT 10""",
            tenant_id,
        )
    return {
        "tenant_id": tenant_id,
        "period": "last_30_days",
        "procurement": record_to_dict(proc),
        "sales_marketplace": record_to_dict(listings),
        "inventory": record_to_dict(inventory),
        "price_alerts": [record_to_dict(a) for a in alerts],
    }


# ── NEW tools required by market_skill.py ─────────────────────
def _observed_price(value) -> float:
    try:
        price = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise HTTPException(424, "Observed market price unavailable") from exc
    if not math.isfinite(price) or price <= 0:
        raise HTTPException(424, "Observed market price unavailable")
    return price


async def tool_get_market_price(args: dict) -> dict:
    tenant_id = args.get("tenant_id")
    crop = args.get("crop", "wheat")
    market = args.get("market", "sanaa")
    async with tenant_connection(tenant_id) as conn:
        row = await conn.fetchrow(
            """SELECT AVG(price_usd) AS avg_price, MAX(recorded_date) AS observed_date,
                      COUNT(*) AS sample_count
               FROM market_price_history
               WHERE category=$1 AND market_location=$2 AND currency='USD'
                 AND price_usd > 0 AND recorded_date <= CURRENT_DATE
                 AND recorded_date >= CURRENT_DATE - INTERVAL '7 days'""",
            crop,
            market,
        )
    if not row or not row["sample_count"] or not row["observed_date"]:
        raise HTTPException(424, "Observed market price unavailable")
    # The current schema records currency, but no quantity unit. Do not invent
    # a USD/kg denominator, exchange rate, trend, or fresh observation time.
    return {
        "price_usd": _observed_price(row["avg_price"]),
        "currency": "USD",
        "unit": None,
        "updated": str(row["observed_date"]),
        "sample_count": int(row["sample_count"]),
        "aggregation": "mean_last_7_days",
    }


async def tool_get_price_trend(args: dict) -> dict:
    tenant_id = args.get("tenant_id")
    crop = args.get("crop", "wheat")
    market = args.get("market", "sanaa")
    async with tenant_connection(tenant_id) as conn:
        rows = await conn.fetch(
            """SELECT recorded_date, AVG(price_usd) AS price_usd
               FROM market_price_history
               WHERE category=$1 AND market_location=$2 AND currency='USD'
                 AND price_usd > 0 AND recorded_date <= CURRENT_DATE
                 AND recorded_date >= CURRENT_DATE - INTERVAL '30 days'
               GROUP BY recorded_date ORDER BY recorded_date DESC""",
            crop,
            market,
        )
    if not rows:
        raise HTTPException(424, "Observed market history unavailable")
    prices = [_observed_price(row["price_usd"]) for row in rows]
    change = (prices[0] - prices[-1]) / prices[-1] * 100 if len(prices) > 1 else None
    return {
        "current_price_usd": prices[0],
        "currency": "USD",
        "unit": None,
        "historical_change_pct": round(change, 2) if change is not None else None,
        "observation_count": len(rows),
        "updated": str(rows[0]["recorded_date"]),
        "period_start": str(rows[-1]["recorded_date"]),
        "trend_data": [
            {"date": str(row["recorded_date"]), "price_usd": price}
            for row, price in zip(rows[:7], prices[:7], strict=True)
        ],
    }


async def tool_create_forward_contract(args: dict) -> dict:
    # FIX(صدق): كانت هذه الأداة تلفّق عقداً — تخترع agreed_price و
    # total_contract_value ومعرّفاً عشوائيّاً وحالة "pending" دون أيّ حفظ في القاعدة
    # ولا جدول عقود آجلة موجود في المهاجرات. تلفيق أرقام ماليّة وسجلّ عقدٍ لا وجود
    # له ينتهك مبدأ «صدق». حتى يُصمَّم جدول العقود الآجلة ومنطق التسعير الحقيقيّ،
    # نُصرّح بعدم التنفيذ بصدق (501) بدل إعادة أرقام مُلفّقة.
    raise HTTPException(
        501,
        "العقود الآجلة غير مُنفَّذة بعد — لا يُصدَر سعرٌ أو عقدٌ مُلفّق (لا جدول/تسعير حقيقيّ).",
    )


# ── MCP Endpoints ────────────────────────────────────────────
class MCPCallRequest(BaseModel):
    name: str
    arguments: dict = Field(default_factory=dict)


@app.get("/v1/mcp/tools", dependencies=[Depends(require_scope("market:read"))])
@app.get(
    "/v1/mcp/tools/list",
    dependencies=[Depends(require_scope("market:read"))],
    include_in_schema=False,
)
async def mcp_tools_list():
    return {
        "tools": [
            {
                "name": "market_search_products",
                "description": "Search agricultural products catalog",
            },
            {"name": "market_get_supplier", "description": "Get supplier details"},
            {"name": "market_create_procurement", "description": "Create procurement order"},
            {"name": "market_get_procurement_status", "description": "Check order status"},
            {"name": "market_create_sales_listing", "description": "List farm produce for sale"},
            {"name": "market_search_sales", "description": "Search crop sales listings"},
            {"name": "market_price_history", "description": "Get historical price trends"},
            {"name": "market_analytics_dashboard", "description": "Market analytics snapshot"},
            {
                "name": "get_market_price",
                "description": "Current market price for crop",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "crop": {"type": "string", "default": "wheat"},
                        "market": {"type": "string", "default": "sanaa"},
                    },
                },
                "annotations": {"readOnlyHint": True, "destructiveHint": False},
            },
            {
                "name": "get_price_trend",
                "description": "Observed price history; not a forecast",
                "inputSchema": {
                    "type": "object",
                    "properties": {
                        "crop": {"type": "string", "default": "wheat"},
                        "market": {"type": "string", "default": "sanaa"},
                    },
                },
                "annotations": {"readOnlyHint": True, "destructiveHint": False},
            },
            {
                "name": "create_forward_contract",
                "description": "Create forward sales contract (NOT IMPLEMENTED — returns 501; no fabricated price)",
            },
        ]
    }


_MARKET_WRITE_TOOLS = {
    "market_create_procurement",
    "market_create_sales_listing",
    "create_forward_contract",
}


@app.post("/v1/mcp/tools/call")
async def mcp_tools_call(req: MCPCallRequest, user: dict = Depends(require_scope("market:read"))):
    handlers = {
        "market_search_products": tool_search_products,
        "market_get_supplier": tool_get_supplier,
        "market_create_procurement": tool_create_procurement,
        "market_get_procurement_status": tool_get_procurement_status,
        "market_create_sales_listing": tool_create_sales_listing,
        "market_search_sales": tool_search_sales,
        "market_price_history": tool_price_history,
        "market_analytics_dashboard": tool_analytics_dashboard,
        "get_market_price": tool_get_market_price,
        "get_price_trend": tool_get_price_trend,
        "create_forward_contract": tool_create_forward_contract,
    }
    handler = handlers.get(req.name)
    if not handler:
        raise HTTPException(404, f"Unknown tool: {req.name}")

    # عزل المستأجِر الحاسم: tenant_id من التوكن المُتحقَّق لا من جسم الطلب (كان قابلاً
    # للانتحال ⇒ قراءة/كتابة عابرة المستأجرين). نحقن المُتحقَّق فوق أيّ قيمة مُرسَلة.
    trusted_tenant = user.get("tenant_id")
    if not trusted_tenant:
        raise HTTPException(401, "Token missing tenant_id")
    args = dict(req.arguments or {})
    args["tenant_id"] = trusted_tenant
    # أدوات الكتابة/الصرف تتطلّب market:write (كانت بـmarket:read فقط ⇒ توكن قراءة يشتري).
    if req.name in _MARKET_WRITE_TOOLS:
        _require_market_write(user)
    try:
        result = await handler(args)
        return {
            "content": [
                {"type": "text", "text": json.dumps(result, ensure_ascii=False, default=str)}
            ],
            "isError": False,
        }
    except HTTPException:
        raise
    except Exception as e:
        logger.error("Tool %s error: %s", req.name, type(e).__name__)
        return {
            "content": [
                {
                    "type": "text",
                    "text": json.dumps({"error": "tool_execution_failed"}, ensure_ascii=False),
                }
            ],
            "isError": True,
        }


# ── REST Endpoints (FIXED: auth required) ────────────────────
@app.get("/v1/products")
async def api_search_products(
    q: str | None = None,
    category: str | None = None,
    limit: int = 20,
    user: dict = Depends(_get_current_user),
):
    return await tool_search_products(
        {"query": q or "", "category": category, "limit": limit, "tenant_id": user.get("tenant_id")}
    )


@app.get("/v1/suppliers/{supplier_id}")
async def api_get_supplier(supplier_id: str, user: dict = Depends(_get_current_user)):
    return await tool_get_supplier({"supplier_id": supplier_id, "tenant_id": user.get("tenant_id")})


@app.post("/v1/procurement")
async def api_create_procurement(body: dict, user: dict = Depends(_get_current_user)):
    # Same write scope as the MCP tool: a read-only token must not create orders here.
    _require_market_write(user)
    # tenant من التوكن لا من الجسم (منع كتابة عابرة المستأجرين).
    return await tool_create_procurement({**(body or {}), "tenant_id": user.get("tenant_id")})


@app.get("/v1/procurement/{order_id}")
async def api_get_procurement(order_id: str, user: dict = Depends(_get_current_user)):
    return await tool_get_procurement_status(
        {"order_id": order_id, "tenant_id": user.get("tenant_id")}
    )


@app.post("/v1/sales")
async def api_create_sales(body: dict, user: dict = Depends(_get_current_user)):
    _require_market_write(user)
    return await tool_create_sales_listing({**(body or {}), "tenant_id": user.get("tenant_id")})


@app.get("/v1/sales")
async def api_search_sales(
    crop: str | None = None,
    grade: str | None = None,
    limit: int = 20,
    user: dict = Depends(_get_current_user),
):
    return await tool_search_sales(
        {
            "crop_type": crop,
            "quality_grade": grade,
            "limit": limit,
            "tenant_id": user.get("tenant_id"),
        }
    )


@app.get("/v1/price-history/{category}")
async def api_price_history(category: str, days: int = 90, user: dict = Depends(_get_current_user)):
    return await tool_price_history(
        {"category": category, "days": days, "tenant_id": user.get("tenant_id")}
    )


@app.get("/v1/analytics/{tenant_id}")
async def api_analytics(tenant_id: str, user: dict = Depends(_get_current_user)):
    # tenant من التوكن لا من المسار (منع قراءة تحليلات مستأجِر آخر).
    return await tool_analytics_dashboard({"tenant_id": user.get("tenant_id")})


@app.get("/healthz")
@app.get("/health")
async def health():
    db_ok = False
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
            db_ok = True
    except Exception as e:  # noqa: BLE001
        logger.debug("فحص صحّة DB فشل: %s", type(e).__name__)
    return {"status": "alive", "service": "market-mcp", "db_connected": db_ok}


@app.get("/readyz")
async def readyz():
    # FIX: كان يُعيد "ready" ثابتاً دون فحص القاعدة ⇒ المُنسّق يوجّه حركةً حتى وقاعدة
    # البيانات معطّلة. الآن نفحص جاهزيّة القاعدة فعليّاً (مرآة لمسبار /healthz):
    # احصل على pool ونفّذ SELECT 1. fail-closed: قاعدة **مُهيّأة** لكن غير قابلة
    # للوصول ⇒ 503 (لا توجّه حركة). وضع بلا قاعدة مقصود (DATABASE_URL غير مضبوط) ⇒
    # نبقى جاهزين كي لا يرفّ CI (نُحاكي تدرّج /healthz: لا قاعدة ⇒ ليس فشلاً).
    if not DATABASE_URL:
        return {"status": "ready", "version": "9.1.0", "db_configured": False}
    try:
        pool = await get_pool()
        async with pool.acquire() as conn:
            await conn.fetchval("SELECT 1")
    except Exception as e:  # noqa: BLE001
        logger.warning("readyz: فحص جاهزيّة القاعدة فشل: %s", type(e).__name__)
        raise HTTPException(503, "قاعدة البيانات غير جاهزة") from e
    return {"status": "ready", "version": "9.1.0", "db_configured": True}


transport = StreamableHTTPTransport(
    app,
    required_scope="market:read",
    allowed_tools=frozenset({"get_market_price", "get_price_trend"}),
)


if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
