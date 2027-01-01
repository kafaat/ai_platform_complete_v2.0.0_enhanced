"""Runtime implementation for ERP/Odoo bridge sync and provider state.

Extracted from ``main.py`` as a behavior-preserving P1 decomposition step.
Routes still import these names through ``main`` re-exports, while the mutable
ERP/Odoo/DB state now lives here instead of bloating the FastAPI entrypoint.
"""

from __future__ import annotations

import asyncio
import hashlib
import html
import json
import logging
import math
import os
import sys
import uuid
from collections import Counter
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from pathlib import Path
from typing import Any

import asyncpg
import httpx

try:
    from shared.logging_config import setup_logging

    logger = setup_logging("erp-bridge")
except ImportError:
    logging.basicConfig(
        level=logging.INFO, format='{"time":"%(asctime)s","svc":"erp-bridge","msg":"%(message)s"}'
    )
    logger = logging.getLogger("erp-bridge")

# ── Config ────────────────────────────────────────────────────
ODOO_URL = os.getenv("ODOO_URL", "http://sahool-odoo:8069")
ODOO_DB = os.getenv("ODOO_DB", "sahool_erp")
ODOO_USER = os.getenv("ODOO_USER", "admin")
ODOO_PASSWORD = os.getenv("ODOO_PASSWORD")  # CRIT-ODOO-01: no default — must be set in env
ODOO_API_KEY = os.getenv("ODOO_API_KEY", "")  # preferred over password

SAHOOL_DB_URL = os.getenv("DATABASE_URL", "")
SAHOOL_API_URL = os.getenv("SAHOOL_API_URL", "http://sahool-auth:8000")
SAHOOL_AGENT_TOKEN = os.getenv("SAHOOL_AGENT_TOKEN", "")

SYNC_INTERVAL_SEC = int(os.getenv("SYNC_INTERVAL_SEC", "300"))  # 5 min
WEBHOOK_SECRET = os.getenv("WEBHOOK_SECRET", "")

# ── صدق عزل المستأجر للكتالوج الوارد من Odoo ─────────────────────
# كتالوج Odoo (product.product / res.partner المورّدون) عالميّ على مستوى المنصّة
# بطبيعته، لا مملوكاً لمستأجر واحد: المفتاح الفريد لمزامنته في المنصّة هو معرّف
# Odoo نفسه عالميّاً — `ON CONFLICT (odoo_product_id)` و`ON CONFLICT (odoo_partner_id)`
# (راجع الفهارس الفريدة بلا tenant_id في migrations/v9_odoo_bridge.sql على
# market_products/market_suppliers: صفّ واحد لكلّ سجلّ Odoo عبر كلّ المنصّة).
# لذا لا نفرض tenant_id على صفوف الكتالوج المُزامَنة — فرضه يناقض المفتاح الفريد
# العالميّ ويُلفّق ملكيّةً لا وجود لها (الفهرس الفريد لـinventory_stock يُرحّب صراحةً
# بـtenant_id=NULL: COALESCE(tenant_id::text,'default')).
#
# لكن إن قرّر مشغّل أنّ نشره أحاديّ المستأجر وأراد إسناد الكتالوج لمستأجر صريح،
# نقرأ ODOO_SYNC_TENANT_ID من البيئة (UUID صريح، لا تلفيق). فارغ ⇒ كتالوج عالميّ.
ODOO_SYNC_TENANT_ID = os.getenv("ODOO_SYNC_TENANT_ID", "").strip() or None

_pool: asyncpg.Pool | None = None
_odoo_uid: int | None = None
_odoo_auth_cache: dict = {}


def _selected_erp_provider() -> str:
    """Return normalized ERP_PROVIDER. Unknown values fail-safe to none at provider factory."""
    return os.getenv("ERP_PROVIDER", "erpnext").strip().lower()


def get_active_erp_provider():
    """Build the selected ERP provider without constructing Odoo unless explicitly selected.

    ADR-0001: erp-bridge must work with ERPNext, Odoo, or no ERP at all; Odoo is optional.
    """
    try:
        from erp_provider import get_erp_provider
    except ModuleNotFoundError:
        # Unit tests and importlib-based loaders may execute this file without
        # services/odoo-bridge on sys.path. Load the sibling provider explicitly
        # instead of requiring process-global path mutation.
        bridge_dir = str(Path(__file__).resolve().parent)
        if bridge_dir not in sys.path:
            sys.path.insert(0, bridge_dir)
        from erp_provider import get_erp_provider

    selected = _selected_erp_provider()
    return get_erp_provider(odoo_client=get_odoo() if selected == "odoo" else None)


# ══════════════════════════════════════════════════════════════
# Odoo JSON-RPC Client
# ══════════════════════════════════════════════════════════════
class OdooClient:
    def __init__(self, url: str, db: str, username: str, password: str, api_key: str = ""):
        self.url = url.rstrip("/")
        self.db = db
        self.username = username
        self.password = password
        self.api_key = api_key
        self.uid: int | None = None
        self._session = httpx.AsyncClient(timeout=30.0)

    async def authenticate(self) -> int:
        """Authenticate and return user ID."""
        payload = {
            "jsonrpc": "2.0",
            "method": "call",
            "params": {
                "service": "common",
                "method": "authenticate",
                "args": [self.db, self.username, self.api_key or self.password, {}],
            },
            "id": 1,
        }
        r = await self._session.post(f"{self.url}/jsonrpc", json=payload)
        r.raise_for_status()
        result = r.json()
        if "error" in result:
            raise RuntimeError(f"Odoo auth failed: {result['error']}")
        self.uid = result["result"]
        logger.info(f"Odoo authenticated: uid={self.uid}")
        return self.uid

    async def call(self, model: str, method: str, args: list = None, kwargs: dict = None) -> Any:
        """Call Odoo object method via JSON-RPC."""
        if self.uid is None:
            await self.authenticate()
        payload = {
            "jsonrpc": "2.0",
            "method": "call",
            "params": {
                "service": "object",
                "method": "execute_kw",
                "args": [
                    self.db,
                    self.uid,
                    self.api_key or self.password,
                    model,
                    method,
                    args or [],
                    kwargs or {},
                ],
            },
            "id": hashlib.md5(
                f"{model}:{method}:{datetime.now()}".encode(), usedforsecurity=False
            ).hexdigest()[:8],
        }
        r = await self._session.post(f"{self.url}/jsonrpc", json=payload)
        r.raise_for_status()
        result = r.json()
        if "error" in result:
            raise RuntimeError(f"Odoo RPC error: {result['error']}")
        return result["result"]

    async def search_read(
        self, model: str, domain: list, fields: list, limit: int = 0, order: str = ""
    ) -> list[dict]:
        kwargs = {"fields": fields}
        if limit:
            kwargs["limit"] = limit
        if order:
            kwargs["order"] = order
        return await self.call(model, "search_read", [domain], kwargs)

    async def create(self, model: str, values: dict) -> int:
        return await self.call(model, "create", [values])

    async def write(self, model: str, ids: list[int], values: dict) -> bool:
        return await self.call(model, "write", [ids, values])

    async def unlink(self, model: str, ids: list[int]) -> bool:
        return await self.call(model, "unlink", [ids])

    async def close(self):
        await self._session.aclose()


# Global client
_odoo: OdooClient | None = None


def get_odoo() -> OdooClient:
    global _odoo
    if _odoo is None:
        _odoo = OdooClient(ODOO_URL, ODOO_DB, ODOO_USER, ODOO_PASSWORD, ODOO_API_KEY)
    return _odoo


# ══════════════════════════════════════════════════════════════
# Sync State Manager (DB)
# ══════════════════════════════════════════════════════════════
async def get_pool() -> asyncpg.Pool | None:
    # The lifespan is the only owner: it creates the pool whenever SAHOOL_DB_URL is set (and
    # refuses to start otherwise) and closes it on shutdown. No lazy fallback, so a caller
    # racing shutdown gets None instead of opening a second pool that nothing closes.
    return _pool


class ERPSyncDatabaseUnavailable(RuntimeError):
    """An ERP sync cannot proceed without its live database pool."""


async def _require_sync_pool() -> asyncpg.Pool:
    pool = await get_pool()
    if pool is None:
        raise ERPSyncDatabaseUnavailable("erp_sync_database_unavailable")
    return pool


# ── مخطّط المزامنة المطلوب (ERP-SYNC-SCHEMA-HONESTY) ──────────────────────────
# كلّ خطوة مزامنة تكتب/تقرأ جداول بعينها. odoo_sync_state/odoo_sync_log تُنشئهما
# migrations/v9_odoo_bridge.sql؛ أمّا جداول البيانات أدناه فلا تُنشئها أيّ هجرة في
# المستودع (تدقيق R4) — فكانت كلّ مزامنة تفشل بـUndefinedTableError بينما /v1/sync يردّ
# «queued». نتحقّق من وجودها صراحةً ونرفض/نُعلن بدل أن نفشل بصمت.
ERP_SYNC_CORE_TABLES: tuple[str, ...] = ("odoo_sync_state", "odoo_sync_log")
ERP_SYNC_ENTITY_TABLES: dict[str, tuple[str, ...]] = {
    "products": ("inventory_stock",),
    "suppliers": ("suppliers",),
    "warehouses": ("inventory_locations",),
    "procurement": ("procurement_orders", "procurement_order_items"),
    "procurement_inbound": ("procurement_orders",),
    "costs": ("field_cost_ledger",),
}


async def ping_database(pool) -> None:
    """``SELECT 1`` على ``pool`` — يرفع إن تعذّرت القاعدة (فحص الحياة الداخليّ لـ``/readyz``)."""
    async with pool.acquire() as conn:
        await conn.fetchval("SELECT 1")


async def absent_tables(pool, tables: list[str]) -> list[str]:
    """أيّ ``tables`` لا وجود لها — ``to_regclass`` بلا امتياز على الجدول، بلا DDL. مُرتَّبة."""
    async with pool.acquire() as conn:
        rows = await conn.fetch(
            "SELECT t AS table_name, to_regclass(t) IS NOT NULL AS present "
            "FROM unnest($1::text[]) AS t",
            list(tables),
        )
    return sorted(r["table_name"] for r in rows if not r["present"])


async def erp_sync_schema_status() -> dict[str, Any]:
    """أيّ جداول المزامنة غائبة؟ — ``to_regclass`` بلا امتياز على الجدول، بلا DDL.

    يُرجع ``ready`` عامّاً و``entities[e].missing_tables`` لكلّ خطوة (تشمل الجداول الأساسيّة)،
    فيُرفض/يُتخطّى ما ينقصه مخطّطه فقط. بلا مجمّع اتّصال ⇒ ``checked=False`` (لا ادّعاء جاهزيّة).
    """
    pool = await get_pool()
    if pool is None:
        return {
            "checked": False,
            "ready": False,
            "reason": "erp_sync_database_unavailable",
            "missing_tables": [],
            "entities": {},
        }
    wanted = sorted(set(ERP_SYNC_CORE_TABLES).union(*ERP_SYNC_ENTITY_TABLES.values()))
    missing = await absent_tables(pool, wanted)
    entities = {}
    for entity, tables in ERP_SYNC_ENTITY_TABLES.items():
        gone = [t for t in (*ERP_SYNC_CORE_TABLES, *tables) if t in missing]
        entities[entity] = {"ready": not gone, "missing_tables": gone}
    status: dict[str, Any] = {
        "checked": True,
        "ready": not missing,
        "missing_tables": missing,
        "entities": entities,
    }
    if missing:
        status["reason"] = "erp_schema_missing"
    return status


async def _run_migrations():
    """لا DDL هنا — الجداول تُنشأ بواسطة sahool-migrate؛ نتحقّق فقط ونُعلن الغائب.

    ERR-BRIDGE-001: كانت تُنشئ odoo_sync_state هنا (CREATE TABLE) لكنّ sahool_app
    يفتقر إلى امتياز CREATE على schema public (مُزال بـREVOKE في apply_in_compose.sh)،
    فكان lifespan ينهار قبل أن يبدأ uvicorn تلقّي الطلبات ⇒ healthcheck يفشل دائماً.
    الإصلاح: DDL في ملفّ هجرة (sahool_user مُمتاز) لا في وقت تشغيل الخدمة.
    R4: كانت تُسجّل «tables pre-created» دون تحقّق؛ الآن تُسجّل ERROR بالجداول الغائبة
    (بلا رفع — الحياة مستقلّة؛ /readyz و/v1/sync يرفضان بـerp_schema_missing).
    """
    status = await erp_sync_schema_status()
    if status["checked"] and not status["ready"]:
        logger.error(
            "erp_schema_missing: ERP sync tables absent %s — /readyz=503 and /v1/sync is "
            "rejected until a migration creates them",
            status["missing_tables"],
        )
    elif status["checked"]:
        logger.info("DB schema: ERP sync tables present")


async def get_last_sync(entity: str, direction: str, *, connection=None) -> datetime | None:
    if connection is None:
        pool = await get_pool()
        if not pool:
            raise RuntimeError("erp_sync_database_unavailable")
        async with pool.acquire() as conn:
            return await get_last_sync(entity, direction, connection=conn)
    row = await connection.fetchrow(
        "SELECT last_sync_at FROM odoo_sync_state WHERE entity=$1 AND direction=$2",
        entity,
        direction,
    )
    return row["last_sync_at"] if row else None


async def set_last_sync(entity: str, direction: str, sync_at: datetime, *, connection=None):
    if connection is None:
        pool = await get_pool()
        if not pool:
            raise RuntimeError("erp_sync_database_unavailable")
        async with pool.acquire() as conn:
            return await set_last_sync(entity, direction, sync_at, connection=conn)
    await connection.execute(
        "INSERT INTO odoo_sync_state (entity, direction, last_sync_at) VALUES ($1,$2,$3) "
        "ON CONFLICT (entity, direction) DO UPDATE SET last_sync_at=$3",
        entity,
        direction,
        sync_at,
    )


@asynccontextmanager
async def _catalog_sync_batch(provider: str, entity: str, legacy_entity: str):
    """Serialize a catalog and commit its cursor in the same transaction as rows.

    The cursor is captured BEFORE fetching, so updates during the request remain
    eligible next time. Inclusive provider filters also retain equal timestamps.
    """
    pool = await _require_sync_pool()
    key = f"{provider}.{entity}"
    async with pool.acquire() as conn, conn.transaction():
        await conn.execute(
            "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))", f"erp_sync:{key}"
        )
        last = await get_last_sync(key, "erp_to_sahool", connection=conn)
        started_at = datetime.now(UTC)
        yield conn, last.isoformat() if last else None
        await set_last_sync(key, "erp_to_sahool", started_at, connection=conn)
        if provider == "odoo":
            await set_last_sync(legacy_entity, "odoo_to_sahool", started_at, connection=conn)


async def log_sync_record(
    direction: str,
    entity: str,
    odoo_id: int | None,
    sahool_id: str | None,
    status: str,
    details: str = "",
    *,
    connection=None,
):
    if connection is not None:
        await connection.execute(
            """INSERT INTO odoo_sync_log
                (direction, entity, odoo_id, sahool_id, status, details)
                VALUES ($1,$2,$3,$4,$5,$6)""",
            direction,
            entity,
            odoo_id,
            sahool_id,
            status,
            details,
        )
        return
    pool = await get_pool()
    if not pool:
        return
    async with pool.acquire() as conn:
        await log_sync_record(
            direction, entity, odoo_id, sahool_id, status, details, connection=conn
        )


# ══════════════════════════════════════════════════════════════
# Odoo → SAHOOL Sync (Master Data)
# ══════════════════════════════════════════════════════════════
async def sync_products():
    """Sync selected ERP products → SAHOOL inventory items.

    ADR-0001: provider-neutral. Uses ERPProvider.list_products(); Odoo is just one optional
    implementation. Existing DB column names keep the historic `odoo_*` names, but values are
    namespaced by provider for non-Odoo providers to avoid collisions.
    """
    provider = get_active_erp_provider()
    if provider.name == "none":
        await log_sync_record(
            "erp_to_sahool", "products", None, None, "skipped", "ERP provider disabled"
        )
        logger.info("ERP disabled → products sync skipped")
        return

    synced = 0
    async with _catalog_sync_batch(provider.name, "products", "product.product") as (conn, since):
        products = await provider.list_products(since=since)
        for item in products:
            external_id = item.get("external_id") or item.get("code") or item.get("name")
            if external_id is None:
                raise ValueError("erp_row_missing_external_id")
            product_key = (
                str(external_id) if provider.name == "odoo" else f"{provider.name}:{external_id}"
            )
            name = item.get("name") or item.get("code") or product_key
            category = item.get("category") or "General"
            uom = item.get("uom") or "Unit"
            cost = float(item.get("cost") or 0)
            supplier = item.get("supplier") or f"{provider.name} Sync"

            if ODOO_SYNC_TENANT_ID:
                await conn.execute(
                    """INSERT INTO inventory_stock (item_name, category, unit, unit_cost_usd,
                            quantity_in_stock, reorder_level, supplier, odoo_product_id,
                            tenant_id, last_synced_at)
                        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,NOW())
                        ON CONFLICT (odoo_product_id) DO UPDATE SET
                            item_name=$1, category=$2, unit=$3, unit_cost_usd=$4,
                            supplier=$7, tenant_id=$9, last_synced_at=NOW()""",
                    name,
                    category,
                    uom,
                    cost,
                    0,
                    10,
                    supplier,
                    product_key,
                    ODOO_SYNC_TENANT_ID,
                )
            else:
                await conn.execute(
                    """INSERT INTO inventory_stock (item_name, category, unit, unit_cost_usd,
                            quantity_in_stock, reorder_level, supplier, odoo_product_id, last_synced_at)
                        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,NOW())
                        ON CONFLICT (odoo_product_id) DO UPDATE SET
                            item_name=$1, category=$2, unit=$3, unit_cost_usd=$4,
                            supplier=$7, last_synced_at=NOW()""",
                    name,
                    category,
                    uom,
                    cost,
                    0,
                    10,
                    supplier,
                    product_key,
                )
            synced += 1

    await log_sync_record(
        "erp_to_sahool",
        "products",
        None,
        None,
        "success",
        f"Synced {synced} products from {provider.name}",
    )
    logger.info("Products synced from %s: %s", provider.name, synced)


async def sync_suppliers():
    """Sync selected ERP suppliers → SAHOOL suppliers."""
    provider = get_active_erp_provider()
    if provider.name == "none":
        await log_sync_record(
            "erp_to_sahool", "suppliers", None, None, "skipped", "ERP provider disabled"
        )
        logger.info("ERP disabled → suppliers sync skipped")
        return

    synced = 0
    async with _catalog_sync_batch(provider.name, "suppliers", "res.partner") as (conn, since):
        suppliers = await provider.list_suppliers(since=since)
        for item in suppliers:
            external_id = item.get("external_id") or item.get("code") or item.get("name")
            if external_id is None:
                raise ValueError("erp_row_missing_external_id")
            supplier_key = (
                str(external_id) if provider.name == "odoo" else f"{provider.name}:{external_id}"
            )
            name = item.get("name") or supplier_key
            phone = item.get("phone") or ""
            email = item.get("email") or ""
            address = item.get("address") or ""

            if ODOO_SYNC_TENANT_ID:
                await conn.execute(
                    """INSERT INTO suppliers (name, contact_person, phone, email, address,
                            rating, categories, active, odoo_partner_id, tenant_id, last_synced_at)
                        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,$10,NOW())
                        ON CONFLICT (odoo_partner_id) DO UPDATE SET
                            name=$1, phone=$3, email=$4, address=$5,
                            tenant_id=$10, last_synced_at=NOW()""",
                    name,
                    name,
                    phone,
                    email,
                    address,
                    4.0,
                    ["general"],
                    True,
                    supplier_key,
                    ODOO_SYNC_TENANT_ID,
                )
            else:
                await conn.execute(
                    """INSERT INTO suppliers (name, contact_person, phone, email, address,
                            rating, categories, active, odoo_partner_id, last_synced_at)
                        VALUES ($1,$2,$3,$4,$5,$6,$7,$8,$9,NOW())
                        ON CONFLICT (odoo_partner_id) DO UPDATE SET
                            name=$1, phone=$3, email=$4, address=$5, last_synced_at=NOW()""",
                    name,
                    name,
                    phone,
                    email,
                    address,
                    4.0,
                    ["general"],
                    True,
                    supplier_key,
                )
            synced += 1

    await log_sync_record(
        "erp_to_sahool",
        "suppliers",
        None,
        None,
        "success",
        f"Synced {synced} suppliers from {provider.name}",
    )
    logger.info("Suppliers synced from %s: %s", provider.name, synced)


async def sync_warehouses():
    """Sync selected ERP warehouses/locations → SAHOOL inventory locations."""
    provider = get_active_erp_provider()
    if provider.name == "none":
        await log_sync_record(
            "erp_to_sahool", "warehouses", None, None, "skipped", "ERP provider disabled"
        )
        logger.info("ERP disabled → warehouses sync skipped")
        return

    pool = await _require_sync_pool()
    whs = await provider.list_warehouses()
    synced = 0
    async with pool.acquire() as conn:
        for w in whs:
            external_id = w.get("external_id") or w.get("code") or w.get("name")
            if external_id is None:
                logger.warning("ERP warehouse skipped: missing external id")
                continue
            warehouse_key = (
                str(external_id) if provider.name == "odoo" else f"{provider.name}:{external_id}"
            )
            await conn.execute(
                """INSERT INTO inventory_locations (location_name, location_code, odoo_warehouse_id)
                    VALUES ($1,$2,$3)
                    ON CONFLICT (odoo_warehouse_id) DO UPDATE SET location_name=$1, location_code=$2""",
                w.get("name") or warehouse_key,
                w.get("code") or warehouse_key,
                warehouse_key,
            )
            synced += 1
    await log_sync_record(
        "erp_to_sahool",
        "warehouses",
        None,
        None,
        "success",
        f"Synced {synced} warehouses from {provider.name}",
    )
    logger.info("Warehouses synced from %s: %s", provider.name, synced)


# ══════════════════════════════════════════════════════════════
# SAHOOL → Odoo Sync (Transactions)
# ══════════════════════════════════════════════════════════════
def _is_odoo_record_id(value: Any) -> bool:
    """Odoo create/search receipts are positive integer IDs, never booleans."""
    return isinstance(value, int) and not isinstance(value, bool) and value > 0


def _exact_odoo_name_pattern(name: str) -> str:
    """Odoo =ilike uses a LIKE pattern; escape literal wildcard characters."""
    return name.strip().replace("\\", "\\\\").replace("%", "\\%").replace("_", "\\_")


def _unique_named_odoo_record_id(rows: Any, expected_name: str) -> int | None:
    """Do not infer a canonical vendor/product ID from one fuzzy name hit."""
    if not isinstance(rows, list) or len(rows) != 1 or not isinstance(rows[0], dict):
        return None
    row = rows[0]
    name, record_id = row.get("name"), row.get("id")
    if (
        not isinstance(name, str)
        or not name.strip()
        or name.strip().casefold() != expected_name.strip().casefold()
        or not _is_odoo_record_id(record_id)
    ):
        return None
    return record_id


def _finite_procurement_number(value: Any, field: str) -> float:
    """Convert the existing numeric payload without accepting bool or non-finite values."""
    if isinstance(value, bool):
        raise ValueError(f"purchase_order_line_invalid: {field}")
    try:
        number = float(value)
    except (TypeError, ValueError, OverflowError) as exc:
        raise ValueError(f"purchase_order_line_invalid: {field}") from exc
    if not math.isfinite(number):
        raise ValueError(f"purchase_order_line_invalid: {field}")
    return number


# Keep the local lock to avoid tying up pool slots; the PostgreSQL session lock
# serializes all bridge workers sharing the canonical procurement database.
_procurement_sync_lock = asyncio.Lock()


@asynccontextmanager
async def _procurement_connection(pool):
    """Own the shared queue while allowing send-intent transactions to commit."""
    key = "erp_sync:odoo.procurement"
    while True:
        async with pool.acquire() as conn:
            # Do not pin a pool slot while another process owns the export queue.
            # The winning session still owns the lock through durable intent and
            # receipt, which is required for cross-process serialization.
            if await conn.fetchval("SELECT pg_try_advisory_lock(hashtextextended($1, 0))", key):
                try:
                    yield conn
                    return
                finally:
                    await conn.execute("SELECT pg_advisory_unlock(hashtextextended($1, 0))", key)
        await asyncio.sleep(0.05)


def _procurement_date(value: Any) -> str:
    """Canonical UTC second precision used by Odoo date_order."""
    if isinstance(value, str):
        value = datetime.fromisoformat(value)
    if not isinstance(value, datetime):
        raise ValueError("purchase_order_date_invalid")
    if value.tzinfo is None:
        value = value.replace(tzinfo=UTC)
    return value.astimezone(UTC).strftime("%Y-%m-%d %H:%M:%S")


def _prepare_procurement_items(items):
    """Validate every explicit commercial term before provider writes or receipt."""
    if not items:
        # Record the attempt through the ordinary failure path so empty
        # orders do not indefinitely occupy the first retry slots.
        raise ValueError("purchase_order_items_missing")

    # Preflight the entire order before any provider call. A malformed
    # later line must not leave an avoidable partial order in Odoo.
    # Missing cost or supplier is unknown: the unverified legacy
    # producer convention is not an authorization to guess a zero
    # value or inherit another line's supplier. Require explicit
    # commercial terms on every line before contacting the provider.
    prepared_lines = []
    for it in items:
        item_name = it.get("item_name")
        if not isinstance(item_name, str) or not item_name.strip():
            raise ValueError("purchase_order_product_invalid: لا منتج صريح صالح")
        quantity = _finite_procurement_number(it.get("quantity"), "quantity")
        price = _finite_procurement_number(it.get("unit_cost_usd"), "unit_cost_usd")
        if quantity <= 0:
            raise ValueError("purchase_order_line_invalid: quantity")
        if price < 0:
            raise ValueError("purchase_order_line_invalid: unit_cost_usd")
        prepared_lines.append({"name": item_name, "product_qty": quantity, "price_unit": price})

    supplier_name = items[0].get("supplier")
    if not isinstance(supplier_name, str) or not supplier_name.strip():
        raise ValueError("purchase_order_supplier_invalid: لا مورّد صريح صالح")
    supplier_name = supplier_name.strip()
    # Odoo purchase.order is single-vendor. The external legacy
    # producer's convention for an omitted later supplier is unverified;
    # require explicit, consistent names rather than silently inheriting.
    for item in items[1:]:
        item_supplier = item.get("supplier")
        if not isinstance(item_supplier, str) or not item_supplier.strip():
            raise ValueError("purchase_order_supplier_invalid: لا مورّد صريح صالح")
        if item_supplier.strip().casefold() != supplier_name.casefold():
            raise ValueError("purchase_order_supplier_conflict: تعارض مورّد البنود")
    return prepared_lines, supplier_name


def _procurement_local_snapshot(row, prepared_lines, supplier_name):
    """Compare the normalized business inputs, including duplicate line multiplicity."""
    notes = row.get("notes")
    if notes is not None and not isinstance(notes, str):
        raise ValueError("purchase_order_notes_invalid")
    return (
        str(row["tenant_id"]),
        notes or "",
        _procurement_date(row["created_at"]) if row["created_at"] else None,
        supplier_name.casefold(),
        Counter((line["name"], line["product_qty"], line["price_unit"]) for line in prepared_lines),
    )


def _procurement_payload(row, origin: str, supplier_id: int, resolved_lines: list) -> dict:
    notes = row.get("notes")
    if notes is not None and not isinstance(notes, str):
        raise ValueError("purchase_order_notes_invalid")
    if any(
        (ord(char) < 32 and char not in "\r\n\t") or char in "\ufffe\uffff" for char in notes or ""
    ):
        raise ValueError("purchase_order_notes_invalid")
    lines = [{"product_id": prod_id, **line} for prod_id, line in resolved_lines]
    # Sorting preserves duplicate line multiplicity but ignores database row order.
    return {
        "tenant_id": str(row["tenant_id"]),
        "origin": origin,
        "partner_id": supplier_id,
        "notes": (notes or "") + "\nSynced from SAHOOL",
        "date_order": _procurement_date(row["created_at"]) if row["created_at"] else None,
        "lines": sorted(lines, key=lambda line: json.dumps(line, sort_keys=True)),
    }


def _provider_order_notes(notes: str, detail: dict) -> str:
    # The durable business digest covers the original text, including on legacy retries.
    if detail["schema"] == "sahool.erp_purchase_order_attempt.v1":
        return notes
    # Odoo 17 stores purchase.order.notes as sanitized HTML. Send literal text
    # in a stable paragraph and verify the full value on every readback.
    text = notes.replace("\r\n", "\n").replace("\r", "\n")
    escaped = html.escape(text, quote=False).replace("\xa0", "&nbsp;")
    # Odoo treats a leading "--" next to a child <br> as an email signature.
    lines = (f"<span>{line}</span>" if line else "" for line in escaped.split("\n"))
    return "<p>" + "<br>".join(lines) + "</p>"


def _procurement_digest(payload: dict) -> str:
    return hashlib.sha256(json.dumps(payload, sort_keys=True).encode()).hexdigest()


def _procurement_provider_identity() -> str:
    # Never store a provider URL or credentials in the audit log.
    return _procurement_digest({"url": ODOO_URL.rstrip("/"), "db": ODOO_DB})


async def _procurement_attempt(conn, order_id) -> dict | None:
    rows = await conn.fetch(
        """SELECT id, status, details FROM odoo_sync_log
           WHERE direction='sahool_to_odoo' AND entity='purchase_order_attempt'
             AND sahool_id=$1 ORDER BY id DESC LIMIT 2""",
        str(order_id),
    )
    if not rows:
        return None
    if len(rows) != 1:
        raise RuntimeError("purchase_order_reconciliation_required: ambiguous send history")
    row = rows[0]
    try:
        details = json.loads(row["details"])
    except (TypeError, ValueError) as exc:
        raise RuntimeError(
            "purchase_order_reconciliation_required: unreadable send intent"
        ) from exc
    if (
        not isinstance(details, dict)
        or details.get("schema")
        not in ("sahool.erp_purchase_order_attempt.v1", "sahool.erp_purchase_order_attempt.v2")
        or details.get("order_id") != str(order_id)
        or row["status"] not in {"reconciliation_required", "success"}
        or not _is_odoo_record_id(row["id"])
    ):
        raise RuntimeError("purchase_order_reconciliation_required: invalid send intent")
    return {"id": row["id"], "status": row["status"], "details": details}


async def _begin_procurement_attempt(conn, row, payload: dict, currency_id: int) -> dict:
    details = {
        "schema": "sahool.erp_purchase_order_attempt.v2",
        "order_id": str(row["order_id"]),
        "provider_identity": _procurement_provider_identity(),
        "currency_id": currency_id,
        "payload_sha256": _procurement_digest(payload),
        "date_order": payload["date_order"] or _procurement_date(datetime.now(UTC)),
    }
    # The caller must commit this intent before any external create. No automatic
    # resend is allowed if an ambiguous outcome remains invisible to search_read.
    result = await conn.fetchrow(
        """INSERT INTO odoo_sync_log
           (direction, entity, sahool_id, status, details)
           VALUES ('sahool_to_odoo','purchase_order_attempt',$1,
                   'reconciliation_required',$2) RETURNING id""",
        str(row["order_id"]),
        json.dumps(details, sort_keys=True),
    )
    if not result or not _is_odoo_record_id(result["id"]):
        raise RuntimeError("purchase_order_reconciliation_required: missing send intent receipt")
    return {"id": result["id"], "status": "reconciliation_required", "details": details}


def _odoo_relation_id(value: Any) -> int | None:
    # search_read many2one values normally arrive as [id, display_name].
    if isinstance(value, (list, tuple)) and len(value) == 2:
        value = value[0]
    return value if _is_odoo_record_id(value) else None


def _procurement_line_key(line: dict) -> tuple:
    return (
        _odoo_relation_id(line.get("product_id")),
        line.get("name"),
        _finite_procurement_number(line.get("product_qty"), "quantity"),
        _finite_procurement_number(line.get("price_unit"), "unit_cost_usd"),
    )


async def _read_procurement_orders(odoo, origin: str) -> list:
    orders = await odoo.search_read(
        "purchase.order",
        [["origin", "=", origin]],
        ["id", "origin", "partner_id", "currency_id", "notes", "date_order", "state", "order_line"],
        limit=2,
    )
    if not isinstance(orders, list):
        raise RuntimeError("purchase_order_origin_read_unavailable")
    return orders


async def _create_procurement_record(conn, odoo, row, local_snapshot, attempt, model, values):
    """Recheck approval after intent commit and fence one provider write at a time."""
    detail = attempt["details"]
    async with conn.transaction():
        if not await _locked_procurement_order_matches(conn, row, local_snapshot):
            return False
        if model == "purchase.order":
            po_id = await odoo.create(model, values)
            if not _is_odoo_record_id(po_id):
                raise RuntimeError("purchase_order_reconciliation_required: missing header receipt")
            detail["receipt"] = po_id
            detail["line_receipts"] = []
        else:
            po_id = detail["receipt"]
            line_id = await odoo.create(model, {"order_id": po_id, **values})
            if not _is_odoo_record_id(line_id):
                raise RuntimeError("purchase_order_reconciliation_required: missing line receipt")
            if line_id in detail["line_receipts"]:
                raise RuntimeError("purchase_order_reconciliation_required: duplicate line receipt")
            detail["line_receipts"].append(line_id)
        # Retain every acknowledged ID even if the next call loses its response.
        changed = await conn.execute(
            """UPDATE odoo_sync_log SET odoo_id=$1, details=$2
               WHERE id=$3 AND entity='purchase_order_attempt'
                 AND status='reconciliation_required'""",
            po_id,
            json.dumps(detail, sort_keys=True),
            attempt["id"],
        )
        if changed != "UPDATE 1":
            raise RuntimeError("purchase_order_reconciliation_required: send intent changed")
    return True


async def _reconcile_procurement_order(
    odoo, existing: list, payload: dict, attempt: dict, currency_id: int
) -> int:
    """Read only: link exactly one complete order to the recorded send intent."""
    detail = attempt["details"]
    if (
        detail.get("provider_identity") != _procurement_provider_identity()
        or detail.get("payload_sha256") != _procurement_digest(payload)
        or len(existing) != 1
        or not isinstance(existing[0], dict)
    ):
        raise RuntimeError("purchase_order_reconciliation_required: unknown or changed intent")
    head = existing[0]
    po_id = head.get("id")
    ids = head.get("order_line")
    currency = head.get("currency_id")
    # Earlier attempts lack a currency checkpoint. They still require a
    # verified USD relation on the actual order before any local link.
    recorded_currency = detail.get("currency_id", currency_id)
    if (
        not _is_odoo_record_id(recorded_currency)
        or recorded_currency != currency_id
        or _odoo_relation_id(currency) != currency_id
        or (isinstance(currency, (list, tuple)) and currency[1] != "USD")
    ):
        raise RuntimeError("purchase_order_reconciliation_required: currency mismatch")
    if (
        not _is_odoo_record_id(po_id)
        or head.get("origin") != payload["origin"]
        or _odoo_relation_id(head.get("partner_id")) != payload["partner_id"]
        or head.get("state") not in {"draft", "sent", "purchase", "done"}
        or head.get("notes") != _provider_order_notes(payload["notes"], detail)
        or _procurement_date(head.get("date_order")) != detail.get("date_order")
        or not isinstance(ids, list)
        or any(not _is_odoo_record_id(i) for i in ids)
        or len(ids) != len(payload["lines"])
        or len(set(ids)) != len(ids)
    ):
        raise RuntimeError("purchase_order_reconciliation_required: incomplete or different header")
    lines = await odoo.search_read(
        "purchase.order.line",
        [["order_id", "=", po_id]],
        ["id", "order_id", "product_id", "name", "product_qty", "price_unit"],
        limit=len(ids) + 1,
    )
    if (
        not isinstance(lines, list)
        or len(lines) != len(ids)
        or any(not isinstance(line, dict) for line in lines)
        or any(_odoo_relation_id(line.get("order_id")) != po_id for line in lines)
        or any(not _is_odoo_record_id(line.get("id")) for line in lines)
        or {line["id"] for line in lines} != set(ids)
    ):
        raise RuntimeError("purchase_order_reconciliation_required: incomplete or different lines")
    if (attempt["status"] == "success" or "receipt" in detail) and (
        not _is_odoo_record_id(detail.get("receipt")) or detail["receipt"] != po_id
    ):
        raise RuntimeError("purchase_order_reconciliation_required: confirmed receipt changed")
    # Acknowledged IDs are checkpointed in canonical payload order. Sorting
    # IDs or comparing only the multiset of terms would permit a line swap.
    known = detail.get("line_receipts", [])
    if (
        not isinstance(known, list)
        or any(not _is_odoo_record_id(i) for i in known)
        or len(set(known)) != len(known)
        or not set(known).issubset(ids)
    ):
        raise RuntimeError("purchase_order_reconciliation_required: line receipt changed")
    # Only the last send can lack a checkpoint. A complete readback can
    # identify that one remaining line without issuing another create.
    missing = set(ids).difference(known)
    if len(missing) > 1 or (missing and attempt["status"] == "success"):
        raise RuntimeError("purchase_order_reconciliation_required: ambiguous line receipts")
    receipts = [*known, *missing]
    by_id = {line["id"]: line for line in lines}
    for receipt, expected in zip(receipts, payload["lines"], strict=True):
        if _procurement_line_key(by_id[receipt]) != _procurement_line_key(expected):
            raise RuntimeError("purchase_order_reconciliation_required: line terms changed")
    detail["line_receipts"] = receipts
    return po_id


async def _locked_approved_procurement_header(conn, row):
    """Serialize each provider write with owner changes to approval and identity."""
    current = await conn.fetchrow(
        """SELECT order_id, tenant_id, status, notes, created_at,
                  odoo_sync_status, odoo_document_id
           FROM procurement_orders WHERE order_id=$1 FOR UPDATE""",
        row["order_id"],
    )
    if (
        current is None
        or current["status"] != "approved"
        or current["odoo_sync_status"] not in ("pending", "failed")
        or current["tenant_id"] != row["tenant_id"]
        or current["odoo_document_id"] != row["odoo_document_id"]
    ):
        return None
    return current


async def _locked_procurement_order_matches(conn, row, local_snapshot) -> bool:
    """Recheck the owner state under locks held by the caller's transaction."""
    current = await _locked_approved_procurement_header(conn, row)
    if current is None:
        return False
    current_items = await conn.fetch(
        "SELECT * FROM procurement_order_items WHERE order_id=$1 FOR SHARE", row["order_id"]
    )
    try:
        prepared, supplier = _prepare_procurement_items(current_items)
        current_snapshot = _procurement_local_snapshot(current, prepared, supplier)
    except ValueError as exc:
        raise RuntimeError(
            "purchase_order_reconciliation_required: local business payload changed"
        ) from exc
    if current_snapshot != local_snapshot:
        raise RuntimeError("purchase_order_reconciliation_required: local business payload changed")
    return True


async def _finish_procurement_attempt(conn, row, attempt: dict, po_id: int, local_snapshot) -> None:
    """Persist the local receipt and resolve the existing attempt atomically."""
    if row["odoo_document_id"] not in (None, "") and str(row["odoo_document_id"]) != str(po_id):
        raise RuntimeError("purchase_order_reconciliation_required: local document receipt differs")
    async with conn.transaction():
        if not await _locked_procurement_order_matches(conn, row, local_snapshot):
            raise RuntimeError("purchase_order_reconciliation_required: local order changed")
        changed = await conn.execute(
            """UPDATE procurement_orders
               SET odoo_sync_status='synced', odoo_document_id=$1, odoo_sync_error=NULL
               WHERE order_id=$2 AND status='approved'
                 AND odoo_sync_status IN ('pending','failed')
                 AND tenant_id=$3 AND odoo_document_id IS NOT DISTINCT FROM $4""",
            str(po_id),
            row["order_id"],
            row["tenant_id"],
            row["odoo_document_id"],
        )
        if changed != "UPDATE 1":
            raise RuntimeError("purchase_order_reconciliation_required: local order changed")
        if attempt["status"] != "success":
            changed = await conn.execute(
                """UPDATE odoo_sync_log SET status='success', odoo_id=$1, details=$2
                   WHERE id=$3 AND entity='purchase_order_attempt'
                     AND status='reconciliation_required'""",
                po_id,
                json.dumps({**attempt["details"], "receipt": po_id}, sort_keys=True),
                attempt["id"],
            )
            if changed != "UPDATE 1":
                raise RuntimeError("purchase_order_reconciliation_required: send intent changed")


class ProcurementExportResult:
    """Row-level failures without raising at direct procurement callers."""

    def __init__(self, failed_rows: int):
        self.failed_rows = failed_rows


async def sync_procurement_orders_to_odoo():
    """Push SAHOOL procurement_orders → Odoo purchase.orders, one local run at a time."""
    async with _procurement_sync_lock:
        return await _sync_procurement_orders_to_odoo()


async def _sync_procurement_orders_to_odoo():
    # Select candidates only after acquiring the lock: stale pending rows must not
    # survive another local run's successful commit.
    pool = await _require_sync_pool()
    odoo = get_odoo()
    failed_rows = 0

    async with _procurement_connection(pool) as conn:
        # The documented retry/export workflow selects approved orders only
        # (docs/ODOO_INTEGRATION.md and docs/UNIFIED_SETUP.md). Pending transport
        # state alone is not business approval. Interleave pending and failed queues,
        # filling unused slots from the other queue. Existing owner sync records rotate
        # attempted orders behind never-attempted ones, without unverified retry columns.
        # Like the export identity, this uses the existing globally keyed order_id.
        rows = await conn.fetch(
            """WITH attempts AS (
                   SELECT sahool_id, MAX(created_at) AS attempted_at,
                          count(*) AS attempt_count,
                          sum(CASE WHEN status='preflight_failed' THEN 0 ELSE 1 END)
                              AS uncertain_count
                   FROM odoo_sync_log
                   WHERE direction='sahool_to_odoo' AND entity='purchase.order'
                   GROUP BY sahool_id
               ), queue AS (
                   SELECT p.order_id, p.tenant_id, p.status, p.notes, p.created_at,
                          p.odoo_sync_status, p.odoo_document_id,
                          coalesce(a.attempt_count, 0) AS attempt_count,
                          coalesce(a.uncertain_count, 0) AS uncertain_count,
                          row_number() OVER (
                              PARTITION BY p.odoo_sync_status
                              ORDER BY a.attempted_at NULLS FIRST, p.created_at, p.order_id
                          ) AS queue_position
                   FROM procurement_orders p
                   LEFT JOIN attempts a ON a.sahool_id=CAST(p.order_id AS TEXT)
                   WHERE p.status='approved' AND p.odoo_sync_status IN ('pending','failed')
               )
               SELECT order_id, tenant_id, status, notes, created_at,
                      odoo_sync_status, odoo_document_id, attempt_count, uncertain_count FROM queue
               ORDER BY queue_position,
                        CASE WHEN odoo_sync_status='pending' THEN 0 ELSE 1 END
               LIMIT 50"""
        )

        for row in rows:
            preflight_safe = False
            try:
                attempt = await _procurement_attempt(conn, row["order_id"])
                if attempt is None:
                    # An empty provider read is not proof that a historical send did
                    # not occur. Only new pending orders without prior evidence, or
                    # orders whose entire history proves pre-write failures, may send.
                    if (
                        row["uncertain_count"] != 0
                        or row["odoo_document_id"] not in (None, "")
                        or (row["odoo_sync_status"] == "failed" and row["attempt_count"] == 0)
                    ):
                        raise RuntimeError(
                            "purchase_order_reconciliation_required: unverified legacy send history"
                        )
                    preflight_safe = True
                items = await conn.fetch(
                    "SELECT * FROM procurement_order_items WHERE order_id=$1", row["order_id"]
                )
                prepared_lines, supplier_name = _prepare_procurement_items(items)
                local_snapshot = _procurement_local_snapshot(row, prepared_lines, supplier_name)
                supplier_id = None
                if supplier_name:
                    partner_rows = await odoo.search_read(
                        "res.partner",
                        [
                            ["name", "=ilike", _exact_odoo_name_pattern(supplier_name)],
                            ["supplier_rank", ">", 0],
                        ],
                        ["id", "name"],
                        limit=2,
                    )
                    # A single fuzzy hit is not proof of the intended supplier.
                    supplier_id = _unique_named_odoo_record_id(partner_rows, supplier_name)

                if not _is_odoo_record_id(supplier_id):
                    reason = (
                        "لا مورّد قابل للحلّ الفريد في Odoo "
                        f"(supplier={supplier_name!r}) — لن يُدفع أمر شراء مُلفَّق"
                    )
                    raise ValueError(reason)

                # ٢) حُلّ كلّ منتج فعليّاً قبل أيّ كتابة في Odoo. أيّ منتج غير قابل
                #    للحلّ ⇒ فشل صريح للأمر كلّه (لا prod_id=1 مُلفَّق).
                resolved_lines = []
                unresolved_item = None
                product_ids = {}
                for line in prepared_lines:
                    # Reuse only the exact same query within one order; never reuse
                    # a master-data lookup across orders or collapse duplicate lines.
                    key = _exact_odoo_name_pattern(line["name"])
                    if key not in product_ids:
                        prods = await odoo.search_read(
                            "product.product", [["name", "=ilike", key]], ["id", "name"], limit=2
                        )
                        product_ids[key] = _unique_named_odoo_record_id(prods, line["name"])
                    product_id = product_ids[key]
                    if product_id is None:
                        unresolved_item = line["name"]
                        break
                    resolved_lines.append((product_id, line))

                if len(resolved_lines) != len(prepared_lines):
                    reason = (
                        f"لا منتج قابل للحلّ الفريد في Odoo (item={unresolved_item!r}) — "
                        "لن يُدفع أمر شراء مُلفَّق"
                    )
                    raise ValueError(reason)

                origin = f"SAHOOL-{row['order_id']}"
                payload = _procurement_payload(row, origin, supplier_id, resolved_lines)
                # The source column is unit_cost_usd. Resolve the provider's
                # currency ID explicitly instead of using a vendor default.
                currencies = await odoo.search_read(
                    "res.currency", [["name", "=", "USD"]], ["id", "name"], limit=2
                )
                currency_id = _unique_named_odoo_record_id(currencies, "USD")
                if currency_id is None or currencies[0]["name"] != "USD":
                    raise ValueError("purchase_order_usd_currency_unverified")
                existing_orders = await _read_procurement_orders(odoo, origin)
                if attempt is None:
                    if existing_orders:
                        preflight_safe = False
                        raise RuntimeError(
                            "purchase_order_reconciliation_required: unrecorded origin"
                        )
                    # Commit intent before any provider write. Each write rechecks
                    # approval in its own transaction after this one commits.
                    async with conn.transaction():
                        if not await _locked_procurement_order_matches(conn, row, local_snapshot):
                            failed_rows += 1
                            logger.warning(
                                "PO sync refused before send; local order changed: %s",
                                row["order_id"],
                            )
                            continue
                        # A lost intent receipt leaves an ambiguous outcome.
                        preflight_safe = False
                        attempt = await _begin_procurement_attempt(conn, row, payload, currency_id)
                    po_vals = {
                        "partner_id": supplier_id,
                        "currency_id": currency_id,
                        "origin": origin,
                        "notes": _provider_order_notes(payload["notes"], attempt["details"]),
                        "date_order": attempt["details"]["date_order"],
                    }
                    records = [("purchase.order", po_vals)]
                    records.extend(("purchase.order.line", line) for line in payload["lines"])
                    for model, values in records:
                        sent = await _create_procurement_record(
                            conn, odoo, row, local_snapshot, attempt, model, values
                        )
                        if not sent:
                            break
                    if not sent:
                        failed_rows += 1
                        logger.warning("PO approval changed before create: %s", row["order_id"])
                        continue
                    existing_orders = await _read_procurement_orders(odoo, origin)
                # Creation receipts alone cannot prove that the complete order
                # exists. Apply the same read-only verification on both paths.
                po_id = await _reconcile_procurement_order(
                    odoo, existing_orders, payload, attempt, currency_id
                )
                await _finish_procurement_attempt(conn, row, attempt, po_id, local_snapshot)
                # The durable intent now records success; a secondary log failure
                # must never regress the already committed receipt to failed.
                try:
                    await log_sync_record(
                        "sahool_to_odoo",
                        "purchase.order",
                        po_id,
                        str(row["order_id"]),
                        "success",
                        connection=conn,
                    )
                except Exception as exc:  # noqa: BLE001
                    logger.warning(
                        "PO receipt committed; secondary log unavailable: %s", type(exc).__name__
                    )
                logger.info("PO synced to Odoo: %s", po_id)

            except Exception as e:
                failed_rows += 1
                # The classification and local failure state are committed together.
                # Only failures proven to precede any attempted send may be retried.
                async with conn.transaction():
                    changed = await conn.execute(
                        """UPDATE procurement_orders SET odoo_sync_status='failed', odoo_sync_error=$1
                           WHERE order_id=$2 AND status='approved'
                             AND odoo_sync_status IN ('pending','failed')
                             AND tenant_id=$3 AND odoo_document_id IS NOT DISTINCT FROM $4""",
                        str(e)[:500],
                        row["order_id"],
                        row["tenant_id"],
                        row["odoo_document_id"],
                    )
                    if changed != "UPDATE 1":
                        owner = await conn.fetchrow(
                            "SELECT status, tenant_id FROM procurement_orders WHERE order_id=$1 FOR UPDATE",
                            row["order_id"],
                        )
                        if (
                            owner is not None
                            and owner["tenant_id"] == row["tenant_id"]
                            and owner["status"] == "cancelled"
                        ):
                            logger.warning("PO cancelled during export: %s", row["order_id"])
                            continue
                        raise RuntimeError(
                            "purchase_order_reconciliation_required: local failure state changed"
                        ) from e
                    await log_sync_record(
                        "sahool_to_odoo",
                        "purchase.order",
                        None,
                        str(row["order_id"]),
                        "preflight_failed" if preflight_safe else "failed",
                        str(e)[:500],
                        connection=conn,
                    )
                logger.error(f"PO sync failed {row['order_id']}: {e}")
    return ProcurementExportResult(failed_rows)


# ══════════════════════════════════════════════════════════════
# Odoo → SAHOOL (Purchase Order status pull-back / inbound leg)
# ══════════════════════════════════════════════════════════════
# خريطة حالات purchase.order في Odoo → مفردات حالة procurement_orders في SAHOOL.
#
# صدق المصدر: جدول procurement_orders يُنشأ في خدمة أخرى (لا DDL له داخل هذا
# المستودع)، فلا CHECK enum قابل للاكتشاف هنا. المفردات المُعتمَدة مستخرَجة من
# الكتابات الفعلية في المنصّة:
#   - 'draft' / 'approved'        (docs/LIGHTWEIGHT_INTEGRATION.md, docs/UNIFIED_SETUP.md)
#   - 'draft' / 'pending_approval' / 'approved'  (services/mcp_servers/market_server.py)
# وامتدادات دورة الحياة الطبيعية ('ordered' / 'received' / 'cancelled') لتغطية
# حالات Odoo التي لا مقابل مباشر لها. إن فرضت الخدمة المالكة enum أضيق، تُضبط
# هذه القيم لاحقاً — لا نخترع حالة خارج هذه المفردات المرصودة.
ODOO_PO_STATE_TO_SAHOOL_STATUS = {
    "draft": "draft",  # RFQ مسوّدة
    "sent": "pending_approval",  # RFQ أُرسلت للمورّد
    "purchase": "ordered",  # أمر شراء مؤكَّد
    "done": "received",  # مقفَل/مستلَم
    "cancel": "cancelled",  # ملغى
}


async def sync_purchase_order_inbound(odoo_po_id: int):
    """Odoo purchase.order تغيّرت → اسحب حالتها وحدّث صفّ procurement_orders المرتبط.

    الاتجاه الوارد (odoo_to_sahool) المقابل للدفع الصادر في
    sync_procurement_orders_to_odoo. الربط عبر procurement_orders.odoo_document_id
    (الذي يُضبط = str(po_id) عند الدفع الصادر).
    """
    pool = await _require_sync_pool()
    odoo = get_odoo()

    # 1) اقرأ حالة الأمر من Odoo عبر search_read (طريقة القراءة الموجودة فعلاً
    #    على العميل — لا browse/read منفصل). نُقيّد بالـid لجلب صفّ واحد.
    try:
        po_rows = await odoo.search_read(
            "purchase.order",
            [["id", "=", odoo_po_id]],
            ["id", "name", "state"],
            limit=1,
        )
    except Exception as e:  # noqa: BLE001 — صدق: نُسجّل الفشل لا نُخفيه بـpass صامت
        await log_sync_record(
            "odoo_to_sahool", "purchase.order", odoo_po_id, None, "failed", str(e)[:500]
        )
        logger.error(f"Inbound PO read failed {odoo_po_id}: {e}")
        return

    if not po_rows:
        await log_sync_record(
            "odoo_to_sahool",
            "purchase.order",
            odoo_po_id,
            None,
            "failed",
            "purchase.order غير موجود في Odoo",
        )
        logger.warning(f"Inbound PO {odoo_po_id} not found in Odoo")
        return

    po = po_rows[0]
    odoo_state = po.get("state")
    sahool_status = ODOO_PO_STATE_TO_SAHOOL_STATUS.get(odoo_state)
    if sahool_status is None:
        # صدق: حالة Odoo غير معروفة — لا نخترع تطابقاً، نُسجّلها ونتوقّف.
        await log_sync_record(
            "odoo_to_sahool",
            "purchase.order",
            odoo_po_id,
            None,
            "failed",
            f"حالة Odoo غير معروفة: {odoo_state}",
        )
        logger.warning(f"Inbound PO {odoo_po_id} unknown Odoo state: {odoo_state}")
        return

    # 2) حدّث صفّ SAHOOL المرتبط (الربط = odoo_document_id المضبوط عند الدفع الصادر).
    async with pool.acquire() as conn:
        updated = await conn.fetch(
            """UPDATE procurement_orders
               SET status=$1
               WHERE odoo_document_id=$2
               RETURNING order_id""",
            sahool_status,
            str(odoo_po_id),
        )

    if not updated:
        # لا صفّ مرتبط: قد يكون الأمر أُنشئ في Odoo مباشرةً (لا أصل SAHOOL).
        # صدق: لا نختلق صفّاً — نُسجّل الحالة ونخرج.
        await log_sync_record(
            "odoo_to_sahool",
            "purchase.order",
            odoo_po_id,
            None,
            "skipped",
            f"لا procurement_orders مرتبط بـodoo_document_id={odoo_po_id} (state={odoo_state})",
        )
        logger.info(f"Inbound PO {odoo_po_id}: no linked SAHOOL order (state={odoo_state})")
        return

    sahool_order_id = str(updated[0]["order_id"])
    # 3) سجّل المزامنة في الاتجاه الوارد (يطابق توقيع log_sync_record الصادر).
    await log_sync_record(
        "odoo_to_sahool",
        "purchase.order",
        odoo_po_id,
        sahool_order_id,
        "success",
        f"{odoo_state} → {sahool_status}",
    )
    logger.info(
        f"Inbound PO {odoo_po_id} ({po.get('name')}): "
        f"{odoo_state} → {sahool_status} on order {sahool_order_id}"
    )


class FieldCostRowsFailed(RuntimeError):
    """Some field_cost_ledger rows were not exported; the costs step must not report success."""


class FieldCostReconciliationRequired(FieldCostRowsFailed):
    """A send may have reached ERP; no retry is safe until its outcome is reconciled."""


def _field_cost_operation_id(provider: str, row) -> str:
    """Stable local operation identity, NOT a provider-supported idempotency key."""
    identity = {
        "provider": provider,
        "tenant_id": str(row["tenant_id"]) if row.get("tenant_id") is not None else None,
        "ledger_id": str(row["ledger_id"]),
    }
    return hashlib.sha256(json.dumps(identity, sort_keys=True).encode()).hexdigest()


def _field_cost_payload(row) -> dict:
    return {
        "amount": float(row.get("total_cost_usd", 0) or 0),
        "description": f"{row.get('category', 'cost')} — {row.get('item_name', 'field cost')}",
        "posting_date": row["recorded_at"].strftime("%Y-%m-%d") if row.get("recorded_at") else None,
        "ledger_id": str(row["ledger_id"]),
        "field_id": str(row["field_id"]) if row.get("field_id") is not None else None,
        "tenant_id": str(row["tenant_id"]) if row.get("tenant_id") is not None else None,
    }


async def _finish_field_cost_attempt(conn, attempt: dict, status: str, **outcome) -> None:
    """Complete the existing durable intent, in the caller's short DB transaction."""
    details = {**attempt["details"], **outcome}
    changed = await conn.execute(
        """UPDATE odoo_sync_log SET status=$1, details=$2
           WHERE id=$3 AND entity='field_cost_attempt' AND status='reconciliation_required'""",
        status,
        json.dumps(details, sort_keys=True),
        attempt["id"],
    )
    if changed != "UPDATE 1":
        raise FieldCostReconciliationRequired("field cost attempt changed during send")


async def sync_field_costs_to_odoo():
    """Push SAHOOL field_cost_ledger → selected ERP provider.

    ``failed`` is the existing schema's non-retryable hold. Before external I/O a short
    transaction commits that hold AND a ``reconciliation_required`` send intent in
    odoo_sync_log. Losing a worker/response/receipt/commit can no longer restore ``pending``.
    The operation identity and request digest are local reconciliation evidence; neither
    ERP adapter declares provider-side idempotency or automatic crash recovery.

    A real provider receipt commits ``synced`` and completes the intent together. Only
    NotImplementedError (the provider contract's pre-send configuration rejection) may
    complete it as ``not_sent`` and restore pending. All other unknown outcomes stay held.
    An operator must resolve the intent against provider truth before any pending reset;
    resetting the cost alone does not permit a second send. Missing schema/tenant access
    remains a separate deployment prerequisite; this function never creates tables.
    """
    pool = await _require_sync_pool()
    provider = get_active_erp_provider()
    if provider.name == "none":
        raise FieldCostRowsFailed("field cost posting not configured")

    async with pool.acquire() as conn:
        candidates = await conn.fetch(
            """SELECT ledger_id FROM field_cost_ledger
               WHERE odoo_sync_status='pending' ORDER BY recorded_at LIMIT 100"""
        )

        for candidate in candidates:
            async with conn.transaction():
                row = await conn.fetchrow(
                    """SELECT * FROM field_cost_ledger
                       WHERE ledger_id=$1 AND odoo_sync_status='pending'
                       FOR UPDATE SKIP LOCKED""",
                    candidate["ledger_id"],
                )
                if row is None:
                    continue  # another run holds it or already moved it off pending
                unsettled = await conn.fetchrow(
                    """SELECT id FROM odoo_sync_log
                       WHERE entity='field_cost_attempt' AND sahool_id=$1
                         AND status='reconciliation_required' ORDER BY id DESC LIMIT 1""",
                    str(row["ledger_id"]),
                )
                # Preserve the hold even if somebody resets the ledger without reconciling
                # its intent. This also applies if the selected provider has since changed.
                await conn.execute(
                    "UPDATE field_cost_ledger SET odoo_sync_status='failed' WHERE ledger_id=$1",
                    row["ledger_id"],
                )
                if unsettled is not None:
                    continue
                cost = _field_cost_payload(row)
                details = {
                    "schema": "sahool.erp_field_cost_attempt.v1",
                    "operation_id": _field_cost_operation_id(provider.name, row),
                    "attempt_id": uuid.uuid4().hex,
                    "provider": provider.name,
                    "ledger_id": str(row["ledger_id"]),
                    "tenant_id": cost["tenant_id"],
                    "payload_sha256": hashlib.sha256(
                        json.dumps(cost, sort_keys=True).encode()
                    ).hexdigest(),
                    "reason": "send_intent_without_confirmed_receipt",
                }
                intent = await conn.fetchrow(
                    """INSERT INTO odoo_sync_log
                       (direction, entity, sahool_id, status, details)
                       VALUES ('sahool_to_erp','field_cost_attempt',$1,
                               'reconciliation_required',$2) RETURNING id""",
                    str(row["ledger_id"]),
                    json.dumps(details, sort_keys=True),
                )
                attempt = {"id": intent["id"], "details": details}
            # The transaction MUST exit successfully before calling the external provider.
            await _push_field_cost_row(conn, provider, row, cost, attempt)

        held = await conn.fetchval(
            "SELECT count(*) FROM field_cost_ledger WHERE odoo_sync_status='failed'"
        )
    if held:
        raise FieldCostReconciliationRequired(
            f"{held} field cost row(s) require reconciliation before any resend"
        )


async def _push_field_cost_row(conn, provider, row, cost: dict, attempt: dict) -> bool:
    """Send only after the durable hold; success requires an actual provider receipt."""
    ledger_id = row["ledger_id"]
    try:
        pushed = await provider.push_field_cost(cost)
    except NotImplementedError as e:
        # By provider contract this exception is raised before any external send.
        async with conn.transaction():
            await _finish_field_cost_attempt(
                conn, attempt, "not_sent", reason="posting_not_configured"
            )
            await conn.execute(
                """UPDATE field_cost_ledger SET odoo_sync_status='pending'
                   WHERE ledger_id=$1 AND odoo_sync_status='failed'""",
                ledger_id,
            )
        raise FieldCostRowsFailed("field cost posting not configured") from e
    except Exception as e:  # noqa: BLE001
        async with conn.transaction():
            await _finish_field_cost_attempt(
                conn, attempt, "reconciliation_required", reason=type(e).__name__
            )
        logger.warning("field_cost outcome unknown via %s: %s", provider.name, type(e).__name__)
        return False

    if not isinstance(pushed, str) or not pushed.strip():
        async with conn.transaction():
            await _finish_field_cost_attempt(
                conn, attempt, "reconciliation_required", reason="provider_receipt_missing"
            )
        return False

    receipt = pushed.strip()
    async with conn.transaction():
        changed = await conn.execute(
            """UPDATE field_cost_ledger SET odoo_sync_status='synced', odoo_entry_id=$1
               WHERE ledger_id=$2 AND odoo_sync_status='failed'""",
            f"{provider.name}:{receipt}",
            ledger_id,
        )
        if changed != "UPDATE 1":
            raise FieldCostReconciliationRequired("field cost hold changed during send")
        await _finish_field_cost_attempt(
            conn, attempt, "success", reason="provider_receipt_received", receipt=receipt
        )
    await log_sync_record(
        "sahool_to_erp", "field_cost", None, str(ledger_id), "success", f"provider={provider.name}"
    )
    return True


# ══════════════════════════════════════════════════════════════
# Sync run wrapper — كلّ تشغيل له run_id، وفشل كلّ خطوة مُسجَّل لا صامت (R4)
# ══════════════════════════════════════════════════════════════
def new_sync_run_id() -> str:
    return uuid.uuid4().hex


async def run_sync_job(
    run_id: str, steps: list[tuple[str, Any]], *, trigger: str = "manual"
) -> dict[str, Any]:
    """نفّذ خطوات مزامنة ``(entity, async_callable)`` معزولةً، وأعِد نتيجة كلّ خطوة.

    خطوة ينقصها مخطّطها لا تُنفَّذ (``erp_schema_missing``)؛ فشل خطوة لا يُسقط ما بعدها.
    كلّ فشل يُسجَّل ERROR مع run_id ويُكتب في odoo_sync_log (مرئيّ عبر GET /v1/logs).
    نصّ الاستثناء الخامّ لا يُسجَّل (قد يحمل عناوين/ردود ERP) — صنفه فقط.
    """
    schema = await erp_sync_schema_status()
    results: dict[str, dict[str, Any]] = {}
    for entity, fn in steps:
        gone = schema["entities"].get(entity, {}).get("missing_tables", [])
        if not schema["checked"]:
            outcome: dict[str, Any] = {"status": "failed", "error": schema["reason"]}
        elif gone:
            outcome = {"status": "failed", "error": "erp_schema_missing", "missing_tables": gone}
        else:
            try:
                result = await fn()
                if isinstance(result, ProcurementExportResult) and result.failed_rows:
                    outcome = {
                        "status": "failed",
                        "error": "ProcurementRowsFailed",
                        "failed_rows": result.failed_rows,
                    }
                else:
                    outcome = {"status": "succeeded"}
            except Exception as e:  # noqa: BLE001 — يُسجَّل بصنفه ويستمرّ التشغيل
                outcome = {"status": "failed", "error": type(e).__name__}
        results[entity] = outcome
        if outcome["status"] != "failed":
            continue
        logger.error(
            "ERP sync run %s (%s) step %s failed: %s %s",
            run_id,
            trigger,
            entity,
            outcome["error"],
            outcome.get("missing_tables", ""),
        )
        try:
            await log_sync_record(
                "erp_sync_run",
                entity,
                None,
                run_id,
                "failed",
                f"run_id={run_id} trigger={trigger} error={outcome['error']}",
            )
        except Exception as e:  # noqa: BLE001 — سجلّ قاعدة غائب لا يُخفي سطر ERROR أعلاه
            logger.error(
                "ERP sync run %s: odoo_sync_log write failed: %s", run_id, type(e).__name__
            )
    failed = sum(1 for r in results.values() if r["status"] == "failed")
    status = "succeeded" if not failed else ("failed" if failed == len(results) else "partial")
    if failed:
        logger.error("ERP sync run %s (%s) finished %s: %s", run_id, trigger, status, results)
    else:
        logger.info("ERP sync run %s (%s) succeeded: %s", run_id, trigger, sorted(results))
    return {"run_id": run_id, "trigger": trigger, "status": status, "steps": results}


# ══════════════════════════════════════════════════════════════
# Background Sync Scheduler
# ══════════════════════════════════════════════════════════════
async def periodic_sync():
    while True:
        provider = get_active_erp_provider()
        if provider.name == "none":
            logger.info("ERP provider disabled → periodic ERP sync skipped")
            await asyncio.sleep(SYNC_INTERVAL_SEC)
            continue
        try:
            logger.info("Starting periodic ERP sync via %s...", provider.name)
            steps: list[tuple[str, Any]] = [
                ("products", sync_products),
                ("suppliers", sync_suppliers),
                ("warehouses", sync_warehouses),
            ]
            # Procurement order push/pull is still Odoo-specific until the shared
            # ERPProvider interface grows a procurement contract. Do not construct
            # or require Odoo unless explicitly selected.
            if provider.name == "odoo":
                steps.append(("procurement", sync_procurement_orders_to_odoo))
            steps.append(("costs", sync_field_costs_to_odoo))
            # R4: خطوات معزولة — غياب جدول/فشل خطوة لا يُسقط البقيّة ويُسجَّل بـrun_id.
            await run_sync_job(new_sync_run_id(), steps, trigger="periodic")
        except Exception as e:  # noqa: BLE001
            logger.error("Periodic ERP sync error: %s", type(e).__name__)
        await asyncio.sleep(SYNC_INTERVAL_SEC)
