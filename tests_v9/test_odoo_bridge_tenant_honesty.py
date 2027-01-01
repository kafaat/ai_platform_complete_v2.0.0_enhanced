"""اختبار وحدويّ: صدق جسر Odoo (دفع SAHOOL→Odoo) وعزل المستأجر في الكتالوج.

يثبت أنّ إصلاحات الصدق/العزل في services/odoo-bridge/main.py حقيقيّة:

  (أ) دفع أمر شراء بمورّد غير قابل للحلّ في Odoo ⇒ الأمر يُعلَّم
      odoo_sync_status='failed' ولا يُدفَع أبداً بـpartner_id=1 المُلفَّق
      (لا أيّ purchase.order يُنشأ).
  (ب) دفع أمر بمورّد + منتج محلولَين فعليّاً ⇒ يُدفَع صحيحاً
      (partner_id = معرّف المورّد المحلول، product_id = المنتج المحلول، لا 1).
  (ج) إسناد tenant_id للكتالوج: حين ODOO_SYNC_TENANT_ID غائب ⇒ INSERT بلا
      tenant_id (كتالوج عالميّ)؛ حين مضبوط ⇒ tenant_id الصريح يُمرَّر (لا تلفيق).

نواة نقيّة بلا خدمات: نُحاكي عميل Odoo واتّصال قاعدة البيانات بالكامل (لا HTTP/DB حيّ).

The procurement recovery regressions use this same recording harness: it tests Python
control flow and RPC outcomes, not PostgreSQL enforcement or provider exactly-once.
"""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.security]

ROOT = os.path.join(os.path.dirname(__file__), "..")
ODOO_BRIDGE = os.path.join(ROOT, "services/odoo-bridge")
MAIN_PATH = os.path.join(ODOO_BRIDGE, "main.py")


def _load_main(monkeypatch, *, sync_tenant: str | None = None):
    """يحمّل services/odoo-bridge/main.py باسم فريد مع بيئة محدّدة.

    fastapi/httpx/jwt/asyncpg مطلوبة للاستيراد؛ بيئة الوحدة الخفيفة قد لا تثبّتها
    ⇒ نتخطّى بدل الفشل (يُغطّيه job أثقل)."""
    pytest.importorskip("fastapi")
    pytest.importorskip("httpx")
    pytest.importorskip("jwt")
    pytest.importorskip("asyncpg")
    # This suite verifies the Odoo-backed provider path specifically. ADR-0001
    # allows ERP_PROVIDER to default to another provider/none in deployments, so
    # pin the provider here to keep the tenant-honesty contract scoped to Odoo.
    monkeypatch.setenv("ERP_PROVIDER", "odoo")
    if sync_tenant is None:
        monkeypatch.delenv("ODOO_SYNC_TENANT_ID", raising=False)
    else:
        monkeypatch.setenv("ODOO_SYNC_TENANT_ID", sync_tenant)
    added = ODOO_BRIDGE not in sys.path
    if added:
        sys.path.insert(0, ODOO_BRIDGE)
    try:
        # P1 decomposition: المنطق انتقل إلى erp_runtime.py الشقيقة — نُسقِط النسخة
        # المُخبّأة كي تُعاد قراءتها بالبيئة الجديدة (ODOO_SYNC_TENANT_ID يُقرأ عند
        # الاستيراد)، ونُرجِع وحدة الـruntime نفسها لأنّ monkeypatch على وحدة الواجهة
        # لا يصل globals دوالّ المزامنة.
        sys.modules.pop("erp_runtime", None)
        spec = importlib.util.spec_from_file_location(
            f"sahool_odoo_bridge_test_{sync_tenant or 'global'}", MAIN_PATH
        )
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return sys.modules["erp_runtime"]
    finally:
        # عزل: لا نُبقي نسخة erp_runtime المرتبطة ببيئة هذا الاختبار للاختبارات التالية.
        sys.modules.pop("erp_runtime", None)
        if added and ODOO_BRIDGE in sys.path:
            sys.path.remove(ODOO_BRIDGE)


# ══════════════════════════════════════════════════════════════
# Fakes (عميل Odoo + اتّصال DB + pool)
# ══════════════════════════════════════════════════════════════
class FakeOdoo:
    """عميل Odoo مُحاكى: search_read مُبرمَج، create يُسجّل كلّ إنشاء."""

    def __init__(
        self, *, partners=None, products=None, fail=None, existing=0, expected_origin=None
    ):
        self._partners = partners if partners is not None else []
        self._products = products if products is not None else []
        self.currencies = [{"id": 1, "name": "USD"}]
        self.created: list[tuple[str, dict]] = []
        self.fail = fail
        self.expected_origin = expected_origin
        self.heads = [{"id": n + 1, "origin": expected_origin} for n in range(existing)]
        self.lines = []
        self.calls = []

    async def search_read(self, model, domain, fields, limit=0, order=""):
        self.calls.append((model, domain, limit))
        if model == "res.partner":
            rows = self._partners
        elif model == "product.product":
            rows = self._products
        elif model == "res.currency":
            assert domain == [["name", "=", "USD"]]
            rows = self.currencies
        elif model == "purchase.order":
            if self.expected_origin is not None:
                assert domain == [["origin", "=", self.expected_origin]]
            rows = [head for head in self.heads if domain == [["origin", "=", head["origin"]]]]
        elif model == "purchase.order.line":
            rows = [line for line in self.lines if domain == [["order_id", "=", line["order_id"]]]]
        else:
            if self.expected_origin is not None:
                raise AssertionError(model)
            rows = []
        return list(rows[:limit] if limit else rows)

    async def create(self, model, values):
        if model == "purchase.order":
            self.created.append((model, values))
            self.heads.append(
                {"id": len(self.heads) + 1, "state": "draft", "order_line": [], **values}
            )
            if self.fail == "lost-head-receipt":
                self.fail = None
                raise RuntimeError("synthetic lost receipt after create")
            return self.heads[-1]["id"]
        assert model == "purchase.order.line"
        if self.fail == "line":
            self.fail = None
            raise RuntimeError("synthetic line failure")
        self.created.append((model, values))
        line_id = len(self.lines) + 1
        self.lines.append({"id": line_id, **values})
        head = next(head for head in self.heads if head["id"] == values["order_id"])
        head["order_line"].append(line_id)
        return line_id


class FakeConn:
    """Recording DB double, including only the procurement state needed by unit probes."""

    def __init__(self, *, orders, items, strict_procurement=False):
        self._orders = orders
        self.strict_procurement = strict_procurement
        self.order = orders[0] if orders else None
        self.items = items
        self.status = "pending"
        self.executes: list[tuple[str, tuple]] = []
        self.attempts = {}
        self.history = []
        self.db_lock = asyncio.Lock()

    def transaction(self):
        return FakeAcquire(self)

    async def fetch(self, query, *args):
        if "FROM procurement_orders" in query:
            if self.status not in ("pending", "failed"):
                return []
            if "status='approved'" in query:
                # Model the caller's selection predicate, not PostgreSQL enforcement.
                return [
                    {
                        **row,
                        "odoo_sync_status": self.status,
                        "odoo_document_id": row.get("odoo_document_id"),
                        "attempt_count": len(self.history),
                        "uncertain_count": sum(
                            status != "preflight_failed" for status in self.history
                        ),
                    }
                    for row in self._orders
                    if row.get("status") == "approved"
                ]
            return list(self._orders)
        if "FROM procurement_order_items" in query:
            return list(self.items)
        if "FROM odoo_sync_log" in query and "purchase_order_attempt" in query:
            return [self.attempts[args[0]]] if args[0] in self.attempts else []
        if self.strict_procurement:
            raise AssertionError(query)
        return []

    async def fetchval(self, query, *args):
        if "pg_try_advisory_lock" in query:
            if self.db_lock.locked():
                return False
            await self.db_lock.acquire()
            return True
        raise AssertionError(query)

    async def fetchrow(self, query, *args):
        if "FROM procurement_orders" in query:
            return (
                {
                    **self.order,
                    "odoo_sync_status": self.status,
                    "odoo_document_id": self.order.get("odoo_document_id"),
                }
                if self.order is not None
                else None
            )
        if "INSERT INTO odoo_sync_log" in query and "purchase_order_attempt" in query:
            assert args[0] not in self.attempts, "duplicate send intent"
            record = {
                "id": len(self.attempts) + 1,
                "status": "reconciliation_required",
                "details": args[1],
            }
            self.attempts[args[0]] = record
            return record
        raise AssertionError(query)

    async def execute(self, query, *args):
        self.executes.append((query, args))
        if "pg_advisory_lock" in query:
            await self.db_lock.acquire()
            return "SELECT 1"
        if "pg_advisory_unlock" in query:
            self.db_lock.release()
            return "SELECT 1"
        if "UPDATE odoo_sync_log" in query and "purchase_order_attempt" in query:
            match = next(record for record in self.attempts.values() if record["id"] == args[2])
            match.update(details=args[1])
            if "status='success'" in query:
                match["status"] = "success"
            return "UPDATE 1"
        if "UPDATE procurement_orders" in query:
            if "odoo_sync_status='failed'" in query:
                self.status = "failed"
                self.error = args[0]
                return "UPDATE 1"
            if "odoo_sync_status='synced'" in query:
                self.status = "synced"
                self.document_id = args[0]
                return "UPDATE 1"
        if self.strict_procurement:
            raise AssertionError(query)


class FakeAcquire:
    def __init__(self, conn):
        self._conn = conn

    async def __aenter__(self):
        return self._conn

    async def __aexit__(self, *a):
        return False


class FakePool:
    def __init__(self, conn):
        self._conn = conn

    def acquire(self):
        return FakeAcquire(self._conn)


def _wire(mod, monkeypatch, *, conn, odoo):
    """يربط get_pool/get_odoo/log_sync_record/set_last_sync بالمحاكيات."""

    async def _get_pool():
        return FakePool(conn)

    async def _noop(*a, **k):
        return None

    monkeypatch.setattr(mod, "get_pool", _get_pool)
    monkeypatch.setattr(mod, "get_odoo", lambda: odoo)

    async def log(direction, entity, odoo_id, sahool_id, status, details="", **kwargs):
        if entity == "purchase.order" and direction == "sahool_to_odoo":
            conn.history.append(status)

    monkeypatch.setattr(mod, "log_sync_record", AsyncMock(side_effect=log))
    monkeypatch.setattr(mod, "set_last_sync", _noop)
    monkeypatch.setattr(mod, "get_last_sync", _noop)


# ══════════════════════════════════════════════════════════════
# (أ) مورّد غير محلول ⇒ فشل صريح، لا partner_id=1 مُلفَّق
# ══════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_push_unresolved_supplier_marks_failed_not_partner_1(monkeypatch):
    mod = _load_main(monkeypatch)
    order = {
        "order_id": "PO-1",
        "tenant_id": "t-1",
        "status": "approved",
        "notes": "",
        "created_at": None,
    }
    items = [{"item_name": "Urea", "quantity": 5, "unit_cost_usd": 10, "supplier": "Acme Co"}]
    conn = FakeConn(orders=[order], items=items)
    # لا مورّد مطابق في Odoo، ولا منتج — يجب الفشل عند المورّد أوّلاً.
    odoo = FakeOdoo(partners=[], products=[])
    _wire(mod, monkeypatch, conn=conn, odoo=odoo)

    await mod.sync_procurement_orders_to_odoo()

    # لم يُنشأ أيّ purchase.order مُلفَّق (ولا partner_id=1).
    assert not any(model == "purchase.order" for model, _ in odoo.created), (
        "يجب ألّا يُدفَع أمر شراء حين لا مورّد محلول"
    )
    assert not any(
        v.get("partner_id") == 1 for model, v in odoo.created if model == "purchase.order"
    )
    # الأمر عُلِّم failed (مع سبب).
    failed = [
        (q, a)
        for q, a in conn.executes
        if "odoo_sync_status='failed'" in q and "UPDATE procurement_orders" in q
    ]
    assert failed, "يجب تعليم الأمر failed"
    # السبب يذكر تعذّر حلّ المورّد.
    assert any("مورّد" in str(a[0]) for _, a in failed)


# ══════════════════════════════════════════════════════════════
# (ب) مورّد + منتج محلولان ⇒ دفع صحيح (partner_id الحقيقيّ، لا 1)
# ══════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_push_resolved_supplier_pushes_correctly(monkeypatch):
    mod = _load_main(monkeypatch)
    order = {
        "order_id": "PO-2",
        "tenant_id": "t-1",
        "status": "approved",
        "notes": "n",
        "created_at": None,
    }
    items = [{"item_name": "Urea", "quantity": 5, "unit_cost_usd": 10, "supplier": "Acme Co"}]
    conn = FakeConn(orders=[order], items=items)
    # مورّد حقيقيّ id=42، منتج حقيقيّ id=77.
    odoo = FakeOdoo(partners=[{"id": 42, "name": "Acme Co"}], products=[{"id": 77, "name": "Urea"}])
    _wire(mod, monkeypatch, conn=conn, odoo=odoo)

    await mod.sync_procurement_orders_to_odoo()

    pos = [v for model, v in odoo.created if model == "purchase.order"]
    lines = [v for model, v in odoo.created if model == "purchase.order.line"]
    assert len(pos) == 1, "يجب دفع أمر شراء واحد"
    assert pos[0]["partner_id"] == 42, "partner_id يجب أن يكون المورّد المحلول لا 1"
    assert pos[0]["partner_id"] != 1
    assert len(lines) == 1
    assert lines[0]["product_id"] == 77, "product_id يجب أن يكون المنتج المحلول لا 1"
    assert lines[0]["product_id"] != 1
    # عُلِّم synced لا failed.
    assert any("odoo_sync_status='synced'" in q for q, _ in conn.executes)


# ══════════════════════════════════════════════════════════════
# (ب-٢) منتج غير محلول (المورّد محلول) ⇒ فشل صريح، لا prod_id=1
# ══════════════════════════════════════════════════════════════
@pytest.mark.asyncio
async def test_push_unresolved_product_marks_failed_not_prod_1(monkeypatch):
    mod = _load_main(monkeypatch)
    order = {
        "order_id": "PO-3",
        "tenant_id": "t-1",
        "status": "approved",
        "notes": "",
        "created_at": None,
    }
    items = [{"item_name": "Ghost", "quantity": 1, "unit_cost_usd": 1, "supplier": "Acme Co"}]
    conn = FakeConn(orders=[order], items=items)
    # مورّد محلول، لكن لا منتج مطابق.
    odoo = FakeOdoo(partners=[{"id": 42, "name": "Acme Co"}], products=[])
    _wire(mod, monkeypatch, conn=conn, odoo=odoo)

    await mod.sync_procurement_orders_to_odoo()

    # لا أمر شراء يُنشأ (حلّ المنتج يسبق الكتابة).
    assert not any(model == "purchase.order" for model, _ in odoo.created)
    assert not any(
        v.get("product_id") == 1 for model, v in odoo.created if model == "purchase.order.line"
    )
    failed = [q for q, _ in conn.executes if "odoo_sync_status='failed'" in q]
    assert failed, "يجب تعليم الأمر failed عند تعذّر حلّ المنتج"


# ══════════════════════════════════════════════════════════════
# (ج) إسناد tenant_id للكتالوج — عالميّ افتراضيّاً، صريح عند الضبط
# ══════════════════════════════════════════════════════════════
def _capture_inventory_insert(conn):
    """يُعيد (query, args) لأوّل INSERT INTO inventory_stock نُفّذ."""
    for q, a in conn.executes:
        if "INSERT INTO inventory_stock" in q:
            return q, a
    return None, None


@pytest.mark.asyncio
async def test_catalog_global_when_tenant_unset(monkeypatch):
    mod = _load_main(monkeypatch, sync_tenant=None)
    assert mod.ODOO_SYNC_TENANT_ID is None
    conn = FakeConn(orders=[], items=[])
    odoo = FakeOdoo(
        products=[{"id": 5, "name": "Urea", "standard_price": 3.0}],
    )
    _wire(mod, monkeypatch, conn=conn, odoo=odoo)

    await mod.sync_products()

    q, a = _capture_inventory_insert(conn)
    assert q is not None, "يجب تنفيذ INSERT INTO inventory_stock"
    # كتالوج عالميّ: لا عمود tenant_id في الكتابة.
    assert "tenant_id" not in q, "بلا ODOO_SYNC_TENANT_ID يجب ألّا يُكتب tenant_id (كتالوج عالميّ)"


@pytest.mark.asyncio
async def test_catalog_explicit_tenant_when_set(monkeypatch):
    tenant = "11111111-1111-1111-1111-111111111111"
    mod = _load_main(monkeypatch, sync_tenant=tenant)
    assert mod.ODOO_SYNC_TENANT_ID == tenant
    conn = FakeConn(orders=[], items=[])
    odoo = FakeOdoo(
        products=[{"id": 5, "name": "Urea", "standard_price": 3.0}],
    )
    _wire(mod, monkeypatch, conn=conn, odoo=odoo)

    await mod.sync_products()

    q, a = _capture_inventory_insert(conn)
    assert q is not None
    assert "tenant_id" in q, "مع ODOO_SYNC_TENANT_ID يجب كتابة عمود tenant_id"
    # القيمة المُمرَّرة هي tenant_id الصريح (لا مُلفَّق) — آخر وسيط قبل NOW().
    assert tenant in a, "يجب تمرير tenant_id الصريح المضبوط"


@pytest.mark.asyncio
async def test_suppliers_catalog_global_when_tenant_unset(monkeypatch):
    mod = _load_main(monkeypatch, sync_tenant=None)
    conn = FakeConn(orders=[], items=[])
    odoo = FakeOdoo(
        partners=[{"id": 7, "name": "Acme", "supplier_rank": 1}],
    )
    _wire(mod, monkeypatch, conn=conn, odoo=odoo)

    await mod.sync_suppliers()

    inserts = [q for q, _ in conn.executes if "INSERT INTO suppliers" in q]
    assert inserts, "يجب تنفيذ INSERT INTO suppliers"
    assert all("tenant_id" not in q for q in inserts), (
        "بلا ODOO_SYNC_TENANT_ID يجب ألّا يُكتب tenant_id للمورّدين (كتالوج عالميّ)"
    )


# Procurement recovery regressions: share the existing recorded Odoo and DB doubles.
def _procurement_provider(partners=1, products=1, fail=None, existing=0):
    return FakeOdoo(
        partners=[{"id": n + 1, "name": "Acme"} for n in range(partners)],
        products=[{"id": n + 100, "name": "Urea"} for n in range(products)],
        fail=fail,
        existing=existing,
        expected_origin="SAHOOL-PO-1",
    )


def _wire_procurement(monkeypatch, provider):
    pytest.importorskip("asyncpg")
    pytest.importorskip("httpx")
    path = Path(__file__).resolve().parents[1] / "services/odoo-bridge/erp_runtime.py"
    spec = importlib.util.spec_from_file_location("erp_procurement_test_runtime", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    local = FakeConn(
        strict_procurement=True,
        orders=[
            {
                "order_id": "PO-1",
                "tenant_id": "t-1",
                "status": "approved",
                "notes": "",
                "created_at": None,
            }
        ],
        items=[
            {
                "item_name": "Urea",
                "quantity": 3,
                "unit_cost_usd": 10,
                "supplier": "Acme",
            }
        ],
    )
    _wire(mod, monkeypatch, conn=local, odoo=provider)
    return mod, local


@pytest.mark.asyncio
async def test_procurement_rechecks_approval_before_any_external_create(monkeypatch):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    search_read = provider.search_read

    async def cancel_during_preflight(model, *args, **kwargs):
        result = await search_read(model, *args, **kwargs)
        if model == "purchase.order":
            local.order["status"] = "cancelled"
        return result

    monkeypatch.setattr(provider, "search_read", cancel_during_preflight)
    result = await mod.sync_procurement_orders_to_odoo()

    assert not provider.created
    assert not local.attempts
    assert result.failed_rows == 1
    assert local.order["status"] == "cancelled"
    assert local.status == "pending"


@pytest.mark.asyncio
async def test_duplicate_line_receipt_leaves_procurement_in_reconciliation(monkeypatch):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    local.items.append({**local.items[0], "item_name": "DAP"})
    search_read, create = provider.search_read, provider.create
    line_products = []

    async def find_distinct_products(model, domain, *args, **kwargs):
        if model == "product.product" and domain == [["name", "=ilike", "DAP"]]:
            return [{"id": 101, "name": "DAP"}]
        return await search_read(model, domain, *args, **kwargs)

    async def reuse_line_receipt(model, values):
        if model == "purchase.order.line":
            line_products.append(values["product_id"])
            if provider.lines:
                return provider.lines[0]["id"]
        return await create(model, values)

    monkeypatch.setattr(provider, "search_read", find_distinct_products)
    monkeypatch.setattr(provider, "create", reuse_line_receipt)
    result = await mod.sync_procurement_orders_to_odoo()

    assert sorted(line_products) == [100, 101]
    assert result.failed_rows == 1
    assert local.status == "failed"
    assert "duplicate line receipt" in local.error
    assert local.attempts["PO-1"]["status"] == "reconciliation_required"
    result = await mod.sync_procurement_orders_to_odoo()
    assert result.failed_rows == 1
    assert len(provider.heads) == len(provider.lines) == 1
    assert len(line_products) == 2


@pytest.mark.parametrize("partners,products", [(2, 1), (1, 2)])
@pytest.mark.asyncio
async def test_ambiguous_supplier_or_product_never_writes(monkeypatch, partners, products):
    provider = _procurement_provider(partners=partners, products=products)
    mod, local = _wire_procurement(monkeypatch, provider)
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "failed"
    assert not provider.heads and not provider.lines


@pytest.mark.parametrize("fail", ["line", "lost-head-receipt"])
@pytest.mark.asyncio
async def test_existing_origin_after_partial_write_never_recreates(monkeypatch, fail):
    provider = _procurement_provider(fail=fail)
    mod, local = _wire_procurement(monkeypatch, provider)
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "failed"
    assert len(provider.heads) == 1
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "failed"
    assert "reconciliation_required" in local.error
    assert len(provider.heads) == 1 and not provider.lines


@pytest.mark.parametrize("existing", [1, 2])
@pytest.mark.asyncio
async def test_existing_origin_requires_reconciliation_even_for_pending(monkeypatch, existing):
    provider = _procurement_provider(existing=existing)
    mod, local = _wire_procurement(monkeypatch, provider)
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "failed"
    assert "reconciliation_required" in local.error
    assert len(provider.heads) == existing and not provider.lines


@pytest.mark.asyncio
async def test_unique_links_and_new_origin_preserve_happy_path(monkeypatch):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "synced"
    assert len(provider.heads) == len(provider.lines) == 1
    assert provider.heads[0]["partner_id"] == 1
    assert provider.lines[0]["product_id"] == 100


@pytest.mark.parametrize("reply", [None, False, {}, "", 0])
@pytest.mark.asyncio
async def test_malformed_origin_read_is_not_empty_success(monkeypatch, reply):
    provider = _procurement_provider()
    original = provider.search_read

    async def defective(model, *args, **kwargs):
        if model == "purchase.order":
            return reply
        return await original(model, *args, **kwargs)

    monkeypatch.setattr(provider, "search_read", defective)
    mod, local = _wire_procurement(monkeypatch, provider)
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "failed"
    assert not provider.heads and not provider.lines


@pytest.mark.parametrize("model", ["purchase.order", "purchase.order.line"])
@pytest.mark.parametrize("reply", [None, True, False, 0, -1, "123"])
@pytest.mark.asyncio
async def test_malformed_create_receipt_is_not_success(monkeypatch, model, reply):
    provider = _procurement_provider()
    original = provider.create

    async def defective(target, vals):
        result = await original(target, vals)  # backend may commit despite defective reply
        return reply if target == model else result

    monkeypatch.setattr(provider, "create", defective)
    mod, local = _wire_procurement(monkeypatch, provider)
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "failed"
    assert "reconciliation_required" in local.error
    assert len(provider.heads) == 1
    assert len(provider.lines) == (0 if model == "purchase.order" else 1)
    # A complete lost line receipt is now reconciled read-only. A partial
    # header remains held and must never be re-created or appended to.
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == ("failed" if model == "purchase.order" else "synced")
    assert len(provider.heads) == 1
    assert len(provider.lines) == (0 if model == "purchase.order" else 1)


@pytest.mark.parametrize("model", ["res.partner", "product.product"])
@pytest.mark.parametrize("bad_id", [True, -1, "42"])
@pytest.mark.asyncio
async def test_invalid_resolved_record_id_blocks_any_order(monkeypatch, model, bad_id):
    provider = _procurement_provider()
    original = provider.search_read

    async def defective(target, *args, **kwargs):
        if target == model:
            return [{"id": bad_id}]
        return await original(target, *args, **kwargs)

    monkeypatch.setattr(provider, "search_read", defective)
    mod, local = _wire_procurement(monkeypatch, provider)
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "failed"
    assert not provider.heads and not provider.lines


@pytest.mark.asyncio
async def test_two_concurrent_same_process_exports_cannot_duplicate_order(monkeypatch):
    provider = _procurement_provider()
    original = provider.search_read
    first_origin_read = asyncio.Event()
    release_first = asyncio.Event()

    async def delayed_origin(model, *args, **kwargs):
        # Capture the result before yielding, to recreate the unsafe read/create window.
        result = await original(model, *args, **kwargs)
        if model == "purchase.order" and not first_origin_read.is_set():
            first_origin_read.set()
            await release_first.wait()
        return result

    monkeypatch.setattr(provider, "search_read", delayed_origin)
    mod, local = _wire_procurement(monkeypatch, provider)
    first = asyncio.create_task(mod.sync_procurement_orders_to_odoo())
    await asyncio.wait_for(first_origin_read.wait(), timeout=1)
    second = asyncio.create_task(mod.sync_procurement_orders_to_odoo())
    # All simulated reads/writes otherwise return synchronously; allow the second
    # export to reach the blocked guard (or finish entirely on vulnerable code).
    await asyncio.sleep(0)
    release_first.set()
    await asyncio.wait_for(asyncio.gather(first, second), timeout=1)
    assert local.status == "synced"
    assert len(provider.heads) == len(provider.lines) == 1


@pytest.mark.parametrize(
    "business_status", ["draft", "cancelled", "pending_approval", "rejected", None]
)
@pytest.mark.parametrize("sync_status", ["pending", "failed"])
@pytest.mark.asyncio
async def test_unapproved_or_cancelled_order_never_reaches_provider(
    monkeypatch, business_status, sync_status
):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    local.order["status"] = business_status
    local.status = sync_status
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == sync_status
    assert not provider.calls and not provider.heads and not provider.lines


@pytest.mark.parametrize("failure", ["empty", "supplier", "product", "line"])
@pytest.mark.asyncio
async def test_real_run_wrapper_reports_procurement_unsent_rows(monkeypatch, failure):
    provider = _procurement_provider(
        partners=0 if failure == "supplier" else 1,
        products=0 if failure == "product" else 1,
        fail="line" if failure == "line" else None,
    )
    mod, local = _wire_procurement(monkeypatch, provider)
    if failure == "empty":
        local.items = []
    schema = {"checked": True, "entities": {}}
    monkeypatch.setattr(mod, "erp_sync_schema_status", AsyncMock(return_value=schema))
    another_step = AsyncMock(return_value=17)
    result = await mod.run_sync_job(
        "synthetic-run",
        [
            ("procurement", mod.sync_procurement_orders_to_odoo),
            ("products", another_step),
        ],
    )
    assert result["status"] == "partial"
    assert result["steps"]["procurement"] == {
        "status": "failed",
        "error": "ProcurementRowsFailed",
        "failed_rows": 1,
    }
    assert result["steps"]["products"] == {"status": "succeeded"}
    another_step.assert_awaited_once()
    assert any(
        call.args[:5] == ("erp_sync_run", "procurement", None, "synthetic-run", "failed")
        for call in mod.log_sync_record.await_args_list
    )
    assert local.status != "synced"


@pytest.mark.parametrize("business_status", ["approved", "draft"])
@pytest.mark.asyncio
async def test_real_run_wrapper_succeeds_when_procurement_has_no_failed_rows(
    monkeypatch, business_status
):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    local.order["status"] = business_status
    monkeypatch.setattr(
        mod,
        "erp_sync_schema_status",
        AsyncMock(return_value={"checked": True, "entities": {}}),
    )
    result = await mod.run_sync_job(
        "synthetic-run", [("procurement", mod.sync_procurement_orders_to_odoo)]
    )
    assert result["status"] == "succeeded"
    assert result["steps"]["procurement"] == {"status": "succeeded"}


@pytest.mark.parametrize(
    "entity,method",
    [
        ("warehouses", "sync_warehouses"),
        ("procurement", "sync_procurement_orders_to_odoo"),
        ("costs", "sync_field_costs_to_odoo"),
    ],
)
@pytest.mark.asyncio
async def test_pool_loss_after_schema_snapshot_does_not_report_success(monkeypatch, entity, method):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    warehouse_read = AsyncMock(return_value=[])
    monkeypatch.setattr(provider, "name", "odoo", raising=False)
    monkeypatch.setattr(provider, "list_warehouses", warehouse_read, raising=False)
    monkeypatch.setattr(mod, "get_active_erp_provider", lambda: provider)
    monkeypatch.setattr(mod, "get_pool", AsyncMock(return_value=None))
    monkeypatch.setattr(
        mod,
        "erp_sync_schema_status",
        AsyncMock(return_value={"checked": True, "entities": {}}),
    )
    report = await mod.run_sync_job("lost-pool", [(entity, getattr(mod, method))])
    assert report["status"] == "failed"
    assert report["steps"][entity] == {
        "status": "failed",
        "error": "ERPSyncDatabaseUnavailable",
    }
    warehouse_read.assert_not_awaited()
    assert not provider.calls and not provider.heads and not provider.lines
    assert local.status == "pending"


@pytest.mark.parametrize(
    "first,second",
    [
        ("Acme", "Other Supplier"),
        ("Acme", " "),
        ("Acme", True),
        (" ", " "),
        (True, True),
        (["Acme"], ["Acme"]),
    ],
)
@pytest.mark.asyncio
async def test_conflicting_or_invalid_supplier_never_exports_order(monkeypatch, first, second):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    local.items[0]["supplier"] = first
    local.items.append({**local.items[0], "supplier": second})
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "failed"
    assert not provider.calls and not provider.heads and not provider.lines


@pytest.mark.asyncio
async def test_consistent_supplier_names_allow_multi_line_order(monkeypatch):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    local.items[0]["supplier"] = "Acme"
    local.items.append({**local.items[0], "supplier": " aCMe "})
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "synced"
    assert len(provider.heads) == 1 and len(provider.lines) == 2


@pytest.mark.parametrize("bad_name", [None, "", "  ", True, 123])
@pytest.mark.parametrize("bad_line", [0, 1])
@pytest.mark.asyncio
async def test_invalid_product_name_blocks_all_provider_work(monkeypatch, bad_name, bad_line):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    local.items.append(dict(local.items[0]))
    local.items[bad_line]["item_name"] = bad_name
    original = provider.search_read

    async def missing_product(model, domain, *args, **kwargs):
        if model == "product.product" and domain == [["name", "ilike", bad_name]]:
            return []
        return await original(model, domain, *args, **kwargs)

    monkeypatch.setattr(provider, "search_read", missing_product)
    result = await mod.sync_procurement_orders_to_odoo()
    assert result.failed_rows == 1
    assert local.status == "failed"
    assert not provider.calls and not provider.heads and not provider.lines


@pytest.mark.parametrize("field", ["quantity", "unit_cost_usd"])
@pytest.mark.parametrize(
    "bad_value", ["not-a-number", "", True, False, float("nan"), float("inf"), float("-inf")]
)
@pytest.mark.asyncio
async def test_malformed_numeric_second_line_blocks_all_provider_work(
    monkeypatch, field, bad_value
):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    local.items.append(dict(local.items[0]))
    local.items[1][field] = bad_value
    result = await mod.sync_procurement_orders_to_odoo()
    assert result.failed_rows == 1
    assert local.status == "failed"
    assert not provider.calls and not provider.heads and not provider.lines


@pytest.mark.asyncio
async def test_valid_numeric_strings_and_explicit_zero_cost_still_export(monkeypatch):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    local.items[0]["quantity"] = "3.25"
    local.items[0]["unit_cost_usd"] = "0"
    local.items.append(dict(local.items[0], unit_cost_usd=0))
    local.items.append(dict(local.items[0]))
    result = await mod.sync_procurement_orders_to_odoo()
    assert result.failed_rows == 0
    assert local.status == "synced"
    assert len(provider.heads) == 1 and len(provider.lines) == 3
    assert all(line["product_qty"] == 3.25 and line["price_unit"] == 0.0 for line in provider.lines)


@pytest.mark.parametrize(
    "field,bad_value,omitted",
    [
        ("quantity", 0, False),
        ("quantity", -1, False),
        ("unit_cost_usd", -1, False),
        ("unit_cost_usd", None, False),
        ("unit_cost_usd", None, True),
        ("supplier", None, False),
        ("supplier", None, True),
    ],
)
@pytest.mark.parametrize("bad_line", [0, 1])
@pytest.mark.asyncio
async def test_unverified_procurement_terms_block_all_provider_work(
    monkeypatch, field, bad_value, omitted, bad_line
):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    local.items.append(dict(local.items[0]))
    if omitted:
        del local.items[bad_line][field]
    else:
        local.items[bad_line][field] = bad_value
    result = await mod.sync_procurement_orders_to_odoo()
    assert result.failed_rows == 1
    assert local.status == "failed"
    assert not provider.calls and not provider.heads and not provider.lines


@pytest.mark.parametrize(
    "record_type,bad_record",
    [
        ("supplier", {"id": 1, "name": "Acme Trading"}),
        ("supplier", {"id": 1}),
        ("supplier", {"id": 1, "name": " "}),
        ("supplier", {"id": 1, "name": True}),
        ("supplier", [{"id": 1, "name": "Acme"}, {"id": 2, "name": "Acme"}]),
        ("product", {"id": 100, "name": "Urea 46 Extra"}),
        ("product", {"id": 100}),
        ("product", {"id": 100, "name": " "}),
        ("product", {"id": 100, "name": True}),
        ("product", [{"id": 100, "name": "Urea"}, {"id": 101, "name": "Urea"}]),
    ],
)
@pytest.mark.asyncio
async def test_unique_fuzzy_or_unverified_identity_never_writes(
    monkeypatch, record_type, bad_record
):
    provider = _procurement_provider()
    rows = bad_record if isinstance(bad_record, list) else [bad_record]
    if record_type == "supplier":
        provider._partners = rows
    else:
        provider._products = rows
    mod, local = _wire_procurement(monkeypatch, provider)
    result = await mod.sync_procurement_orders_to_odoo()
    assert result.failed_rows == 1
    assert local.status == "failed"
    assert not provider.heads and not provider.lines and not provider.created


@pytest.mark.asyncio
async def test_exact_normalized_provider_names_required_and_returned(monkeypatch):
    provider = _procurement_provider()
    provider._partners = [{"id": 1, "name": " aCmE "}]
    provider._products = [{"id": 100, "name": " uReA "}]
    mod, local = _wire_procurement(monkeypatch, provider)
    requested_fields = {}
    original = provider.search_read

    async def capture(model, domain, fields, *args, **kwargs):
        requested_fields[model] = fields
        return await original(model, domain, fields, *args, **kwargs)

    monkeypatch.setattr(provider, "search_read", capture)
    result = await mod.sync_procurement_orders_to_odoo()
    assert result.failed_rows == 0
    assert local.status == "synced"
    assert len(provider.heads) == len(provider.lines) == 1
    assert "name" in requested_fields["res.partner"]
    assert "name" in requested_fields["product.product"]


@pytest.mark.asyncio
async def test_procurement_queue_interleaves_new_and_retry_orders_without_starvation(monkeypatch):
    """Exercise the actual ordering SQL (SQLite compatibility fixture, not live PG)."""
    import sqlite3

    provider = _procurement_provider()
    mod = _load_main(monkeypatch)
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE procurement_orders (
            order_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, status TEXT,
            notes TEXT, created_at INTEGER, odoo_sync_status TEXT, odoo_sync_error TEXT,
            odoo_document_id TEXT
        );
        CREATE TABLE odoo_sync_log (
            direction TEXT, entity TEXT, sahool_id TEXT, status TEXT, created_at INTEGER,
            id INTEGER, details TEXT
        );
    """)
    # Older permanently failing orders would have occupied every slot of the old query.
    for index in range(60):
        db.execute(
            "INSERT INTO procurement_orders VALUES (?,?, 'approved', '', ?, 'failed', NULL, NULL)",
            (f"old-{index:02}", "tenant", index),
        )
        db.execute(
            "INSERT INTO odoo_sync_log(direction,entity,sahool_id,status,created_at) VALUES ('sahool_to_odoo', 'purchase.order', ?, 'failed', ?)",
            (f"old-{index:02}", index),
        )
    for index in range(30):
        db.execute(
            "INSERT INTO procurement_orders VALUES (?,?, 'approved', '', ?, 'pending', NULL, NULL)",
            (f"new-{index:02}", "tenant", 100 + index),
        )
    db.execute(
        "INSERT INTO procurement_orders VALUES ('retry-new','tenant','approved','',500,'failed',NULL,NULL)"
    )
    db.execute(
        "INSERT INTO procurement_orders VALUES ('draft','tenant','draft','',0,'pending',NULL,NULL)"
    )
    selected: list[list[str]] = []
    clock = 1000

    class Conn:
        async def fetch(self, query, *args):
            if "procurement_order_items" in query:
                return []  # Unexportable on each attempt; must not occupy future batches forever.
            rows = [dict(row) for row in db.execute(query, args)]
            if "FROM procurement_orders" in query:
                selected.append([row["order_id"] for row in rows])
            return rows

        def transaction(self):
            return FakeAcquire(self)

        async def fetchval(self, query, *args):
            assert "pg_try_advisory_lock" in query
            return True

        async def execute(self, query, *args):
            if "pg_advisory_" in query:
                return "SELECT 1"  # SQLite fixture cannot exercise PostgreSQL locks.
            cursor = db.execute(query, {str(index): arg for index, arg in enumerate(args, 1)})
            return f"UPDATE {cursor.rowcount}"

    async def log(direction, entity, odoo_id, sahool_id, status, details="", *, connection=None):
        nonlocal clock
        clock += 1
        db.execute(
            "INSERT INTO odoo_sync_log(direction,entity,sahool_id,status,created_at) VALUES (?,?,?,?,?)",
            (direction, entity, sahool_id, status, clock),
        )

    monkeypatch.setattr(mod, "get_pool", AsyncMock(return_value=FakePool(Conn())))
    monkeypatch.setattr(mod, "get_odoo", lambda: provider)
    monkeypatch.setattr(mod, "log_sync_record", log)
    try:
        first = await mod.sync_procurement_orders_to_odoo()
        assert first.failed_rows == 50
        assert len(selected[0]) == len(set(selected[0])) == 50
        assert "retry-new" in selected[0]
        assert sum(row.startswith("new-") for row in selected[0]) == 25
        assert (
            db.execute(
                "SELECT COUNT(*) FROM procurement_orders WHERE odoo_sync_status='failed'"
            ).fetchone()[0]
            == 86
        )
        second = await mod.sync_procurement_orders_to_odoo()
        assert second.failed_rows == 50
        assert set(selected[0]).union(selected[1]) >= {f"new-{index:02}" for index in range(30)}
        assert "old-59" in selected[1]
        assert "draft" not in set(selected[0]).union(selected[1])
        assert not provider.calls and not provider.heads and not provider.lines
    finally:
        db.close()


@pytest.mark.asyncio
async def test_inbound_purchase_order_lost_pool_reports_failed_step(monkeypatch):
    provider = _procurement_provider()
    mod, _ = _wire_procurement(monkeypatch, provider)
    monkeypatch.setattr(mod, "get_pool", AsyncMock(return_value=None))
    monkeypatch.setattr(
        mod, "erp_sync_schema_status", AsyncMock(return_value={"checked": True, "entities": {}})
    )
    report = await mod.run_sync_job(
        "inbound-lost-pool", [("procurement_inbound", lambda: mod.sync_purchase_order_inbound(123))]
    )
    assert report["status"] == "failed"
    assert report["steps"]["procurement_inbound"] == {
        "status": "failed",
        "error": "ERPSyncDatabaseUnavailable",
    }
    assert not provider.calls


@pytest.mark.asyncio
async def test_procurement_preserves_nonzero_prices_and_persists_provider_document_receipt(
    monkeypatch,
):
    """Execute real update SQL in a local compatibility fixture (not live PostgreSQL)."""
    import sqlite3
    from datetime import datetime

    provider = _procurement_provider()
    mod = _load_main(monkeypatch)
    db = sqlite3.connect(":memory:")
    db.row_factory = sqlite3.Row
    db.executescript("""
        CREATE TABLE procurement_orders (
            order_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, status TEXT,
            notes TEXT, created_at TEXT, odoo_sync_status TEXT,
            odoo_document_id TEXT, odoo_sync_error TEXT
        );
        CREATE TABLE procurement_order_items (
            order_id TEXT, item_name TEXT, quantity REAL, unit_cost_usd REAL, supplier TEXT
        );
        CREATE TABLE odoo_sync_log (
            id INTEGER PRIMARY KEY, direction TEXT, entity TEXT, sahool_id TEXT,
            status TEXT, created_at INTEGER, odoo_id INTEGER, details TEXT
        );
        INSERT INTO procurement_orders
            VALUES ('PO-1','tenant','approved','','2026-01-01T00:00:00+00:00','pending',NULL,NULL),
                   ('draft','tenant','draft','','2026-01-01T00:00:00+00:00','pending',NULL,NULL);
        INSERT INTO procurement_order_items VALUES
            ('PO-1','Urea',2.5,11.75,'Acme'),('PO-1','Urea',1.25,3.5,'Acme');
    """)

    def parameters(args):
        return {str(index): arg for index, arg in enumerate(args, 1)}

    class Conn:
        async def fetch(self, query, *args):
            rows = [
                dict(row)
                for row in db.execute(
                    query.replace(" FOR SHARE", "").replace(" FOR UPDATE", ""), parameters(args)
                )
            ]
            for row in rows:
                if "created_at" in row:
                    row["created_at"] = datetime.fromisoformat(row["created_at"])
            return rows

        def transaction(self):
            return FakeAcquire(self)  # SQLite-only witness, not atomicity proof.

        async def fetchval(self, query, *args):
            assert "pg_try_advisory_lock" in query
            return True

        async def fetchrow(self, query, *args):
            row = db.execute(
                query.replace(" FOR SHARE", "").replace(" FOR UPDATE", ""), parameters(args)
            ).fetchone()
            return dict(row) if row is not None else None

        async def execute(self, query, *args):
            if "pg_advisory_" in query:
                return "SELECT 1"
            cursor = db.execute(
                query.replace(" FOR SHARE", "").replace(" FOR UPDATE", ""), parameters(args)
            )
            return f"UPDATE {cursor.rowcount}"

    monkeypatch.setattr(mod, "get_pool", AsyncMock(return_value=FakePool(Conn())))
    monkeypatch.setattr(mod, "get_odoo", lambda: provider)
    monkeypatch.setattr(mod, "log_sync_record", AsyncMock())
    try:
        assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 0
        assert sorted((line["product_qty"], line["price_unit"]) for line in provider.lines) == [
            (1.25, 3.5),
            (2.5, 11.75),
        ]
        assert len(provider.heads) == 1
        stored = db.execute(
            "SELECT odoo_sync_status, odoo_document_id FROM procurement_orders WHERE order_id='PO-1'"
        ).fetchone()
        assert tuple(stored) == ("synced", str(provider.heads[0]["id"]))
        draft = db.execute(
            "SELECT odoo_sync_status, odoo_document_id FROM procurement_orders WHERE order_id='draft'"
        ).fetchone()
        assert tuple(draft) == ("pending", None)
        assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 0
        assert len(provider.heads) == 1 and len(provider.lines) == 2
    finally:
        db.close()


@pytest.mark.asyncio
async def test_r12_exact_search_is_not_ambiguous_with_similar_names(monkeypatch):
    provider = _procurement_provider()
    provider._partners.append({"id": 2, "name": "Acme Trading"})
    provider._products.append({"id": 101, "name": "Urea Extra"})
    mod, local = _wire_procurement(monkeypatch, provider)
    original = provider.search_read

    async def exact_domain(model, domain, fields, *args, **kwargs):
        rows = await original(model, domain, fields, *args, **kwargs)
        if model in {"res.partner", "product.product"} and domain[0][1] == "=ilike":
            return [row for row in rows if row["name"].casefold() == domain[0][2].casefold()]
        return rows

    monkeypatch.setattr(provider, "search_read", exact_domain)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 0
    assert local.status == "synced" and provider.heads[0]["partner_id"] == 1
    assert provider.lines[0]["product_id"] == 100


@pytest.mark.asyncio
async def test_r12_lost_final_line_receipt_reconciles_complete_order(monkeypatch):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    original = provider.create

    async def lose_final_receipt(model, vals):
        result = await original(model, vals)
        if model == "purchase.order.line":
            raise RuntimeError("synthetic transport ambiguity")
        return result

    monkeypatch.setattr(provider, "create", lose_final_receipt)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert local.status == "failed" and len(provider.heads) == len(provider.lines) == 1
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 0
    assert local.status == "synced" and len(provider.heads) == len(provider.lines) == 1


@pytest.mark.asyncio
async def test_r12_unknown_header_outcome_with_empty_origin_never_resends(monkeypatch):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    original = provider.create
    sends = 0

    async def invisible_header(model, vals):
        nonlocal sends
        if model == "purchase.order":
            sends += 1
            # A remote transaction might commit after the transport fails or remains
            # invisible to the current read. Empty origin is not proof of non-send.
            raise RuntimeError("synthetic timeout while sending header")
        return await original(model, vals)

    monkeypatch.setattr(provider, "create", invisible_header)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert sends == 1 and local.status == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["price", "name", "line_ids", "state", "notes", "local"])
async def test_r12_changed_or_incomplete_order_never_links_or_resends(monkeypatch, changed):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    original = provider.create

    async def lose_final_receipt(model, vals):
        result = await original(model, vals)
        if model == "purchase.order.line":
            raise RuntimeError("synthetic lost receipt")
        return result

    monkeypatch.setattr(provider, "create", lose_final_receipt)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    if changed == "price":
        provider.lines[0]["price_unit"] = 99
    elif changed == "name":
        provider.lines[0]["name"] = "Different product"
    elif changed == "line_ids":
        provider.heads[0]["order_line"] = []
    elif changed == "state":
        provider.heads[0]["state"] = "cancel"
    elif changed == "notes":
        provider.heads[0]["notes"] = "Different notes"
    else:
        local.items[0]["unit_cost_usd"] = 99
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert local.status == "failed"
    assert len(provider.created) == 2
    assert "reconciliation_required" in local.error


@pytest.mark.asyncio
async def test_r12_send_intent_write_failure_prevents_provider_create(monkeypatch):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)

    async def unavailable(*args):
        raise RuntimeError("synthetic durable intent storage outage")

    monkeypatch.setattr(local, "fetchrow", unavailable)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert not provider.created and local.status == "failed"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "state,history", [("failed", []), ("failed", ["failed"]), ("pending", ["failed"])]
)
async def test_r13_legacy_ambiguous_history_never_resends_even_empty_origin(
    monkeypatch, state, history
):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    local.status = state
    local.history = history
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert local.status == "failed"
    assert "reconciliation_required" in local.error
    assert not provider.created
    assert not local.attempts


@pytest.mark.asyncio
async def test_r13_duplicate_product_resolution_is_one_lookup_per_order(monkeypatch):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    local.items.append({**local.items[0], "quantity": 2})
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 0
    assert len(provider.lines) == 2
    assert [call[0] for call in provider.calls].count("product.product") == 1


@pytest.mark.asyncio
async def test_r13_corrected_preflight_failure_can_retry_with_audited_no_send(monkeypatch):
    provider = _procurement_provider(products=0)
    mod, local = _wire_procurement(monkeypatch, provider)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert local.status == "failed" and local.history == ["preflight_failed"]
    assert not local.attempts and not provider.created
    provider._products = [{"id": 100, "name": "Urea"}]
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 0
    assert local.status == "synced" and local.history == ["preflight_failed", "success"]
    assert len(provider.heads) == len(provider.lines) == 1


@pytest.mark.asyncio
async def test_r13_disappearing_unrecorded_origin_still_cannot_authorize_retry(monkeypatch):
    provider = _procurement_provider(existing=1)
    mod, local = _wire_procurement(monkeypatch, provider)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert local.history == ["failed"]
    provider.heads.clear()
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert "legacy send history" in local.error
    assert not provider.created and not local.attempts


@pytest.mark.asyncio
async def test_r13_local_receipt_without_send_intent_is_not_safe_to_resend(monkeypatch):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    local.order["odoo_document_id"] = "123"
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert "legacy send history" in local.error
    assert not provider.calls and not provider.created


@pytest.mark.asyncio
@pytest.mark.parametrize("field,value", [("created_at", 5), ("notes", 9)])
async def test_r13_invalid_order_payload_is_a_preflight_failure(monkeypatch, field, value):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    local.order[field] = value
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert local.history == ["preflight_failed"] and not provider.created
    assert not local.attempts


@pytest.mark.asyncio
@pytest.mark.parametrize("receipt_error", ["duplicate", "unreadable", "wrong_status", "wrong_id"])
async def test_r13_invalid_durable_intent_history_never_reaches_provider(
    monkeypatch, receipt_error
):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    original = local.fetch
    intent = {
        "id": 1,
        "status": "reconciliation_required",
        "details": '{"schema":"sahool.erp_purchase_order_attempt.v1","order_id":"PO-1"}',
    }
    if receipt_error == "unreadable":
        intent["details"] = "not json"
    elif receipt_error == "wrong_status":
        intent["status"] = "other"
    elif receipt_error == "wrong_id":
        intent["id"] = True

    async def fetch(query, *args):
        if "purchase_order_attempt" in query:
            return [intent, intent] if receipt_error == "duplicate" else [intent]
        return await original(query, *args)

    monkeypatch.setattr(local, "fetch", fetch)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert "reconciliation_required" in local.error
    assert local.history == ["failed"] and not provider.calls


@pytest.mark.asyncio
async def test_r13_missing_durable_intent_receipt_blocks_every_retry(monkeypatch):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    fetchrow = local.fetchrow

    async def lose_intent_receipt(query, *args):
        if "INSERT INTO odoo_sync_log" in query:
            return None
        return await fetchrow(query, *args)

    monkeypatch.setattr(local, "fetchrow", lose_intent_receipt)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert "missing send intent receipt" in local.error
    assert local.history == ["failed"]
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert not provider.created


@pytest.mark.asyncio
async def test_r13_reconcile_many2one_provider_receipts_without_recreates(monkeypatch):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    original_create, original_search = provider.create, provider.search_read

    async def lose_final(model, vals):
        receipt = await original_create(model, vals)
        if model == "purchase.order.line":
            raise RuntimeError("synthetic lost receipt")
        return receipt

    async def many2one(model, *args, **kwargs):
        rows = await original_search(model, *args, **kwargs)
        if model == "purchase.order":
            return [{**row, "partner_id": [row["partner_id"], "Acme"]} for row in rows]
        if model == "purchase.order.line":
            return [
                {
                    **row,
                    "order_id": [row["order_id"], "PO"],
                    "product_id": [row["product_id"], "Urea"],
                }
                for row in rows
            ]
        return rows

    monkeypatch.setattr(provider, "create", lose_final)
    monkeypatch.setattr(provider, "search_read", many2one)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 0
    assert local.status == "synced" and len(provider.created) == 2


@pytest.mark.asyncio
async def test_r13_known_receipt_cannot_change_after_local_reset(monkeypatch):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 0
    local.status = "failed"  # a reset cannot make another provider ID valid
    provider.heads[0]["id"] = 99
    provider.lines[0]["order_id"] = 99
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert "confirmed receipt changed" in local.error
    assert len(provider.created) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("changed", ["local", "intent"])
async def test_r13_changed_status_during_receipt_commit_is_explicit_failure(monkeypatch, changed):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    original = local.execute

    async def changed_update(query, *args):
        if changed == "local" and "odoo_sync_status='synced'" in query:
            return "UPDATE 0"
        if changed == "intent" and "UPDATE odoo_sync_log SET status='success'" in query:
            return "UPDATE 0"
        return await original(query, *args)

    monkeypatch.setattr(local, "execute", changed_update)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert f"{changed if changed == 'intent' else 'local order'} changed" in local.error
    assert len(provider.created) == 2
    # FakeConn does not prove atomic rollback; the live PG test owns that claim.
    assert local.attempts["PO-1"]["status"] == "reconciliation_required"


@pytest.mark.asyncio
async def test_r13_secondary_log_failure_does_not_regress_committed_receipt(monkeypatch):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    monkeypatch.setattr(mod, "log_sync_record", AsyncMock(side_effect=RuntimeError("unavailable")))
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 0
    assert local.status == "synced" and len(provider.created) == 2
    assert local.attempts["PO-1"]["status"] == "success"


@pytest.mark.asyncio
async def test_r13_log_sync_record_uses_supplied_connection_only(monkeypatch):
    mod = _load_main(monkeypatch)
    conn = FakeConn(orders=[], items=[])
    get_pool = AsyncMock(return_value=FakePool(conn))
    monkeypatch.setattr(mod, "get_pool", get_pool)
    await mod.log_sync_record(
        "sahool_to_odoo", "purchase.order", None, "PO-1", "preflight_failed", connection=conn
    )
    get_pool.assert_not_awaited()
    await mod.log_sync_record("sahool_to_odoo", "purchase.order", None, "PO-2", "failed")
    assert [args[3] for query, args in conn.executes if "INSERT INTO odoo_sync_log" in query] == [
        "PO-1",
        "PO-2",
    ]
    monkeypatch.setattr(mod, "get_pool", AsyncMock(return_value=None))
    await mod.log_sync_record("sahool_to_odoo", "purchase.order", None, "PO-3", "failed")
    assert len(conn.executes) == 2


@pytest.mark.asyncio
async def test_r13_waiting_worker_releases_pool_slot_before_backoff(monkeypatch):
    mod = _load_main(monkeypatch)
    conn = FakeConn(orders=[], items=[])
    released = asyncio.Event()
    entered = asyncio.Event()
    await conn.db_lock.acquire()

    class Acquire(FakeAcquire):
        async def __aexit__(self, *args):
            released.set()
            return False

    class Pool(FakePool):
        def acquire(self):
            return Acquire(self._conn)

    async def waiter():
        async with mod._procurement_connection(Pool(conn)):
            entered.set()

    task = asyncio.create_task(waiter())
    try:
        await asyncio.wait_for(released.wait(), 1)
        assert not entered.is_set() and not task.done()
        conn.db_lock.release()
        await asyncio.wait_for(task, 1)
        assert entered.is_set() and not conn.db_lock.locked()
    finally:
        if not task.done():
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)


@pytest.mark.asyncio
async def test_r13_local_receipt_conflict_cannot_be_overwritten_by_reconciliation(monkeypatch):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    original = provider.create

    async def lose_line(model, vals):
        receipt = await original(model, vals)
        if model == "purchase.order.line":
            raise RuntimeError("lost receipt")
        return receipt

    monkeypatch.setattr(provider, "create", lose_line)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    local.order["odoo_document_id"] = "99"
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert "local document receipt differs" in local.error
    assert len(provider.created) == 2


@pytest.mark.asyncio
async def test_r13_preflight_failure_must_not_record_proof_after_local_cas_lost(monkeypatch):
    provider = _procurement_provider(products=0)
    mod, local = _wire_procurement(monkeypatch, provider)
    original = local.execute

    async def changed_update(query, *args):
        if "odoo_sync_status='failed'" in query:
            return "UPDATE 0"
        return await original(query, *args)

    monkeypatch.setattr(local, "execute", changed_update)
    with pytest.raises(RuntimeError, match="local failure state changed"):
        await mod.sync_procurement_orders_to_odoo()
    assert not local.history and not local.attempts and not provider.created


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change", ["quantity", "notes", "added", "invalid", "invalid_notes", "missing", "unchanged"]
)
async def test_r13_receipt_rechecks_local_business_snapshot(monkeypatch, change):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    original = provider.create

    async def mutate_after_line(model, vals):
        receipt = await original(model, vals)
        if model == "purchase.order.line":
            if change == "quantity":
                local.items[0]["quantity"] = 99
            elif change == "notes":
                local.order["notes"] = "Changed after send"
            elif change == "invalid_notes":
                local.order["notes"] = 42
            elif change == "added":
                local.items.append(dict(local.items[0]))
            elif change == "invalid":
                local.items[0]["quantity"] = None
            elif change == "missing":
                local.items.clear()
            else:
                local.items[0]["supplier"] = local.items[0]["supplier"].lower()
        return receipt

    monkeypatch.setattr(provider, "create", mutate_after_line)
    result = await mod.sync_procurement_orders_to_odoo()
    if change == "unchanged":
        assert result.failed_rows == 0
        assert local.status == "synced"
    else:
        assert result.failed_rows == 1
        assert local.status == "failed"
        assert "local business payload changed" in local.error
        assert local.attempts["PO-1"]["status"] == "reconciliation_required"
        assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert len(provider.created) == 2


@pytest.mark.asyncio
async def test_r13_receipt_rejects_local_document_change_before_commit(monkeypatch):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    original = provider.create

    async def change_receipt(model, vals):
        receipt = await original(model, vals)
        if model == "purchase.order.line":
            local.order["odoo_document_id"] = "different"
        return receipt

    monkeypatch.setattr(provider, "create", change_receipt)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert "local order changed" in local.error
    assert local.attempts["PO-1"]["status"] == "reconciliation_required"
    assert len(provider.created) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("boundary", ["after_intent", "after_header"])
async def test_approval_loss_between_provider_writes_stops_next_create(monkeypatch, boundary):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    begin, create = mod._begin_procurement_attempt, provider.create

    async def start(*args):
        attempt = await begin(*args)
        if boundary == "after_intent":
            local.order["status"] = "cancelled"
        return attempt

    async def send(model, vals):
        receipt = await create(model, vals)
        if boundary == "after_header" and model == "purchase.order":
            local.order["status"] = "cancelled"
        return receipt

    monkeypatch.setattr(mod, "_begin_procurement_attempt", start)
    monkeypatch.setattr(provider, "create", send)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert [model for model, _ in provider.created] == (
        [] if boundary == "after_intent" else ["purchase.order"]
    )
    assert local.attempts["PO-1"]["status"] == "reconciliation_required"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "fault", ["lost_line_and_rebound", "missing_line", "different_line", "changed_value"]
)
async def test_confirm_actual_provider_order_and_keep_known_ids_on_retry(monkeypatch, fault):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    create = provider.create

    async def send(model, vals):
        if model == "purchase.order.line" and fault == "missing_line":
            return 4321
        receipt = await create(model, vals)
        if model == "purchase.order.line":
            if fault == "lost_line_and_rebound":
                raise RuntimeError("lost final receipt")
            if fault == "different_line":
                return 4321
            if fault == "changed_value":
                provider.lines[0]["price_unit"] += 1
        return receipt

    monkeypatch.setattr(provider, "create", send)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert local.status == "failed"
    count = len(provider.created)
    if fault == "lost_line_and_rebound":
        provider.heads[0]["id"] = 99
        provider.lines[0]["order_id"] = 99
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert len(provider.created) == count
    assert local.attempts["PO-1"]["status"] == "reconciliation_required"


@pytest.mark.asyncio
@pytest.mark.parametrize("fault", ["checkpoint", "missing_readback", "interrupted_readback"])
async def test_procurement_unconfirmed_receipts_never_authorize_second_send(monkeypatch, fault):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    execute = local.execute
    read = provider.search_read

    async def checkpoint(query, *args):
        if "UPDATE odoo_sync_log SET odoo_id=" in query and fault == "checkpoint":
            return "UPDATE 0"
        return await execute(query, *args)

    async def readback(model, *args, **kwargs):
        if provider.created and model == "purchase.order":
            if fault == "missing_readback":
                return []
            if fault == "interrupted_readback":
                return None
        return await read(model, *args, **kwargs)

    monkeypatch.setattr(local, "execute", checkpoint)
    monkeypatch.setattr(provider, "search_read", readback)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert local.status == "failed"
    assert local.attempts["PO-1"]["status"] == "reconciliation_required"
    assert len(provider.created) == (1 if fault == "checkpoint" else 2)
    monkeypatch.setattr(provider, "search_read", read)
    retry = await mod.sync_procurement_orders_to_odoo()
    assert retry.failed_rows == (1 if fault == "checkpoint" else 0)
    assert len(provider.created) == (1 if fault == "checkpoint" else 2)


@pytest.mark.asyncio
@pytest.mark.parametrize("rebind", [False, True])
async def test_lost_last_receipt_still_binds_preceding_line(monkeypatch, rebind):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    local.items.append({**local.items[0], "quantity": 5})
    create = provider.create

    async def send(model, values):
        receipt = await create(model, values)
        if len(provider.lines) == 2:
            raise ConnectionError("lost final response")
        return receipt

    monkeypatch.setattr(provider, "create", send)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    if rebind:
        provider.heads[0]["order_line"][0] = 99
        provider.lines[0]["id"] = 99
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == int(rebind)
    assert local.status == ("failed" if rebind else "synced")
    assert len(provider.created) == 3


@pytest.mark.asyncio
@pytest.mark.parametrize(
    ("notes", "expected"),
    [
        ("", "<p><br><span>Synced from SAHOOL</span></p>"),
        (
            "--\nNet 30",
            "<p><span>--</span><br><span>Net 30</span><br><span>Synced from SAHOOL</span></p>",
        ),
        (
            "علف <أ> & ماء\r\n٥",
            "<p><span>علف &lt;أ&gt; &amp; ماء</span><br><span>٥</span><br><span>Synced from SAHOOL</span></p>",
        ),
    ],
)
async def test_procurement_sends_plain_terms_as_stable_odoo_html(monkeypatch, notes, expected):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    local.order["notes"] = notes
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 0
    assert provider.heads[0]["notes"] == expected
    assert local.status == "synced"


@pytest.mark.asyncio
async def test_changed_html_terms_stay_unconfirmed_on_readback_and_retry(monkeypatch):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    local.order["notes"] = "Net 30"
    create = provider.create

    async def change_terms(model, values):
        receipt = await create(model, values)
        if model == "purchase.order":
            provider.heads[0]["notes"] = (
                "<p><span>Net 60</span><br><span>Synced from SAHOOL</span></p>"
            )
        return receipt

    monkeypatch.setattr(provider, "create", change_terms)
    for _ in range(2):
        assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
        assert local.status == "failed"
        assert len(provider.created) == 2


@pytest.mark.asyncio
async def test_legacy_plain_notes_reconcile_without_resending(monkeypatch):
    import json

    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    local.order["notes"] = "Field A & B"
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 0
    record = local.attempts["PO-1"]
    detail = json.loads(record["details"])
    assert detail["schema"] == "sahool.erp_purchase_order_attempt.v2"
    detail["schema"] = "sahool.erp_purchase_order_attempt.v1"
    detail.pop("currency_id")
    record.update(details=json.dumps(detail), status="reconciliation_required")
    provider.heads[0]["notes"] = "Field A & B\nSynced from SAHOOL"
    local.status = "failed"
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 0
    assert local.status == "synced" and len(provider.created) == 2


@pytest.mark.asyncio
async def test_unrepresentable_purchase_terms_refused_before_send(monkeypatch):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    local.order["notes"] = "Net\x0130"
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert not provider.created and not local.attempts


@pytest.mark.asyncio
@pytest.mark.parametrize("sent", [0, 1, 2])
async def test_procurement_cancel_after_intent_commit_blocks_create(monkeypatch, sent):
    from contextlib import asynccontextmanager

    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    local.items.append(dict(local.items[0]))
    transaction = local.transaction

    @asynccontextmanager
    async def cancel_after_commit():
        async with transaction() as conn:
            yield conn
        if local.attempts and len(provider.created) == sent:
            local.order["status"] = "cancelled"

    monkeypatch.setattr(local, "transaction", cancel_after_commit)
    result = await mod.sync_procurement_orders_to_odoo()

    assert len(provider.created) == sent
    assert result.failed_rows == 1
    assert local.order["status"] == "cancelled"
    assert local.status == "pending"
    local.order["status"] = "approved"
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert len(provider.created) == sent
    assert local.attempts["PO-1"]["status"] == "reconciliation_required"


def test_r13_payload_rejects_invalid_notes_on_direct_use(monkeypatch):
    mod = _load_main(monkeypatch)
    with pytest.raises(ValueError, match="purchase_order_notes_invalid"):
        mod._procurement_payload({"notes": 42}, "SAHOOL-PO-1", 2, [])


@pytest.mark.asyncio
async def test_cancel_after_last_line_preserves_owner_state_and_intent(monkeypatch):
    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    create = provider.create
    execute = local.execute

    async def cancel_after_line(model, vals):
        receipt = await create(model, vals)
        if model == "purchase.order.line":
            local.order["status"] = "cancelled"
        return receipt

    async def respect_approval(query, *args):
        if "odoo_sync_status='failed'" in query and local.order["status"] == "cancelled":
            return "UPDATE 0"
        return await execute(query, *args)

    monkeypatch.setattr(provider, "create", cancel_after_line)
    monkeypatch.setattr(local, "execute", respect_approval)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert len(provider.created) == 2
    assert local.order["status"] == "cancelled"
    assert local.status == "pending"
    assert local.attempts["PO-1"]["status"] == "reconciliation_required"


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        "reordered",
        "swap",
        "lost_ack_swap",
        "wrong_currency",
        "missing_currency",
        "wrong_currency_name",
        "cancelled",
    ],
)
async def test_purchase_terms_bind_to_receipts_on_readback_and_retry(monkeypatch, change):
    provider = _procurement_provider()
    provider.currencies = [{"id": 37, "name": "USD"}]
    mod, local = _wire_procurement(monkeypatch, provider)
    local.items.append({**local.items[0], "quantity": 5, "unit_cost_usd": 20})
    create = provider.create

    async def send(model, values):
        receipt = await create(model, values)
        head = provider.heads[0]
        if model == "purchase.order":
            head["currency_id"] = [37, "USD"]
            return receipt
        # The provider may allocate opaque IDs and return lines in any order.
        receipt = 300 - receipt
        provider.lines[-1]["id"] = receipt
        head["order_line"][-1] = receipt
        if len(provider.lines) == 2:
            first, second = provider.lines
            if change in ("swap", "lost_ack_swap"):
                for field in ("product_qty", "price_unit"):
                    first[field], second[field] = second[field], first[field]
                if change == "lost_ack_swap":
                    raise TimeoutError("lost final receipt")
            elif change == "wrong_currency":
                head["currency_id"] = [38, "EUR"]
            elif change == "missing_currency":
                del head["currency_id"]
            elif change == "wrong_currency_name":
                head["currency_id"] = [37, "EUR"]
            elif change == "cancelled":
                head["state"] = "cancel"
            else:
                provider.lines.reverse()
                head["order_line"].reverse()
        return receipt

    monkeypatch.setattr(provider, "create", send)
    failed = int(change != "reordered")
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == failed
    if not failed:
        assert local.status == "synced"
        local.status = "failed"  # Verify an existing receipt after a local reset.
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == failed
    assert local.status == ("failed" if failed else "synced")
    assert local.attempts["PO-1"]["status"] == ("reconciliation_required" if failed else "success")
    assert len(provider.created) == 3
    assert provider.created[0][1]["currency_id"] == 37


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "currencies",
    [
        [],
        [{"id": 2, "name": "EUR"}],
        [{"id": True, "name": "USD"}],
        [{"id": 2, "name": "USD"}, {"id": 3, "name": "USD"}],
    ],
)
async def test_unknown_or_ambiguous_usd_blocks_before_send(monkeypatch, currencies):
    provider = _procurement_provider()
    provider.currencies = currencies
    mod, local = _wire_procurement(monkeypatch, provider)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert local.history == ["preflight_failed"]
    assert not provider.created and not local.attempts


@pytest.mark.asyncio
@pytest.mark.parametrize("recorded", [True, 99])
async def test_purchase_currency_checkpoint_must_match_on_retry(monkeypatch, recorded):
    import json

    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 0
    attempt = local.attempts["PO-1"]
    detail = json.loads(attempt["details"])
    assert detail["currency_id"] == 1
    detail["currency_id"] = recorded
    attempt["details"] = json.dumps(detail)
    local.status = "failed"
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert "currency mismatch" in local.error
    assert len(provider.created) == 2


@pytest.mark.asyncio
@pytest.mark.parametrize("status", ["success", "reconciliation_required"])
async def test_missing_line_receipts_cannot_be_reconstructed_by_guessing(monkeypatch, status):
    import json

    provider = _procurement_provider()
    mod, local = _wire_procurement(monkeypatch, provider)
    if status == "reconciliation_required":
        local.items.append({**local.items[0], "quantity": 5, "unit_cost_usd": 20})
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 0
    record = local.attempts["PO-1"]
    detail = json.loads(record["details"])
    assert len(detail["line_receipts"]) == len(local.items)
    detail["line_receipts"] = []
    record.update(details=json.dumps(detail), status=status)
    local.status = "failed"
    writes = len(provider.created)
    assert (await mod.sync_procurement_orders_to_odoo()).failed_rows == 1
    assert local.status == "failed"
    assert len(provider.created) == writes
