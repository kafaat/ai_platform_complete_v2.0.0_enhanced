"""Regression tests for procurement ambiguity and blind retries (no live ERP/DB)."""

from __future__ import annotations

import asyncio
import importlib.util
from pathlib import Path
from unittest.mock import AsyncMock

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.asyncio]


class Conn:
    def __init__(self):
        self.status = "pending"
        self.order = {
            "order_id": "PO-1",
            "tenant_id": "t-1",
            "status": "approved",
            "notes": "",
            "created_at": None,
        }
        self.items = [
            {
                "item_name": "Urea",
                "quantity": 3,
                "unit_cost_usd": 10,
                "supplier": "Acme",
            }
        ]

    async def fetch(self, query, *args):
        if "FROM procurement_orders" in query:
            if "status='approved'" in query and self.order["status"] != "approved":
                return []
            return [self.order] if self.status in ("pending", "failed") else []
        if "FROM procurement_order_items" in query:
            return self.items
        raise AssertionError(query)

    async def execute(self, query, *args):
        if "odoo_sync_status='failed'" in query:
            self.status = "failed"
            self.error = args[0]
        elif "odoo_sync_status='synced'" in query:
            self.status = "synced"
        else:
            raise AssertionError(query)

    def acquire(self):
        return self

    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


class Odoo:
    def __init__(self, partners=1, products=1, fail=None, existing=0):
        self.partners = partners
        self.products = products
        self.fail = fail
        self.heads = [{"id": n + 1, "origin": "SAHOOL-PO-1"} for n in range(existing)]
        self.lines = []
        self.calls = []

    async def search_read(self, model, domain, fields, limit=0, **kwargs):
        self.calls.append((model, domain, limit))
        if model == "res.partner":
            rows = [{"id": n + 1} for n in range(self.partners)]
        elif model == "product.product":
            rows = [{"id": n + 100} for n in range(self.products)]
        elif model == "purchase.order":
            assert domain == [["origin", "=", "SAHOOL-PO-1"]]
            rows = self.heads
        else:
            raise AssertionError(model)
        return rows[:limit] if limit else rows

    async def create(self, model, vals):
        if model == "purchase.order":
            self.heads.append({"id": len(self.heads) + 1, **vals})
            if self.fail == "lost-head-receipt":
                self.fail = None
                raise RuntimeError("synthetic lost receipt after create")
            return self.heads[-1]["id"]
        assert model == "purchase.order.line"
        if self.fail == "line":
            self.fail = None
            raise RuntimeError("synthetic line failure")
        self.lines.append(vals)
        return len(self.lines)


def wire(monkeypatch, provider):
    pytest.importorskip("asyncpg")
    pytest.importorskip("httpx")
    path = Path(__file__).resolve().parents[1] / "services/odoo-bridge/erp_runtime.py"
    spec = importlib.util.spec_from_file_location("erp_procurement_test_runtime", path)
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    local = Conn()
    monkeypatch.setattr(mod, "get_pool", AsyncMock(return_value=local))
    monkeypatch.setattr(mod, "get_odoo", lambda: provider)
    monkeypatch.setattr(mod, "log_sync_record", AsyncMock())
    return mod, local


@pytest.mark.parametrize("partners,products", [(2, 1), (1, 2)])
async def test_ambiguous_supplier_or_product_never_writes(
    monkeypatch, partners, products
):
    provider = Odoo(partners=partners, products=products)
    mod, local = wire(monkeypatch, provider)
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "failed"
    assert not provider.heads and not provider.lines


@pytest.mark.parametrize("fail", ["line", "lost-head-receipt"])
async def test_existing_origin_after_partial_write_never_recreates(monkeypatch, fail):
    provider = Odoo(fail=fail)
    mod, local = wire(monkeypatch, provider)
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "failed"
    assert len(provider.heads) == 1
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "failed"
    assert "reconciliation_required" in local.error
    assert len(provider.heads) == 1 and not provider.lines


@pytest.mark.parametrize("existing", [1, 2])
async def test_existing_origin_requires_reconciliation_even_for_pending(
    monkeypatch, existing
):
    provider = Odoo(existing=existing)
    mod, local = wire(monkeypatch, provider)
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "failed"
    assert "reconciliation_required" in local.error
    assert len(provider.heads) == existing and not provider.lines


async def test_unique_links_and_new_origin_preserve_happy_path(monkeypatch):
    provider = Odoo()
    mod, local = wire(monkeypatch, provider)
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "synced"
    assert len(provider.heads) == len(provider.lines) == 1
    assert provider.heads[0]["partner_id"] == 1
    assert provider.lines[0]["product_id"] == 100


@pytest.mark.parametrize("reply", [None, False, {}, "", 0])
async def test_malformed_origin_read_is_not_empty_success(monkeypatch, reply):
    provider = Odoo()
    original = provider.search_read

    async def defective(model, *args, **kwargs):
        if model == "purchase.order":
            return reply
        return await original(model, *args, **kwargs)

    monkeypatch.setattr(provider, "search_read", defective)
    mod, local = wire(monkeypatch, provider)
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "failed"
    assert not provider.heads and not provider.lines


@pytest.mark.parametrize("model", ["purchase.order", "purchase.order.line"])
@pytest.mark.parametrize("reply", [None, True, False, 0, -1, "123"])
async def test_malformed_create_receipt_is_not_success(monkeypatch, model, reply):
    provider = Odoo()
    original = provider.create

    async def defective(target, vals):
        result = await original(
            target, vals
        )  # backend may commit despite defective reply
        return reply if target == model else result

    monkeypatch.setattr(provider, "create", defective)
    mod, local = wire(monkeypatch, provider)
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "failed"
    assert "reconciliation_required" in local.error
    assert len(provider.heads) == 1
    assert len(provider.lines) == (0 if model == "purchase.order" else 1)
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "failed" and len(provider.heads) == 1
    assert len(provider.lines) == (0 if model == "purchase.order" else 1)


@pytest.mark.parametrize("model", ["res.partner", "product.product"])
@pytest.mark.parametrize("bad_id", [True, -1, "42"])
async def test_invalid_resolved_record_id_blocks_any_order(monkeypatch, model, bad_id):
    provider = Odoo()
    original = provider.search_read

    async def defective(target, *args, **kwargs):
        if target == model:
            return [{"id": bad_id}]
        return await original(target, *args, **kwargs)

    monkeypatch.setattr(provider, "search_read", defective)
    mod, local = wire(monkeypatch, provider)
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "failed"
    assert not provider.heads and not provider.lines


async def test_two_concurrent_same_process_exports_cannot_duplicate_order(monkeypatch):
    provider = Odoo()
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
    mod, local = wire(monkeypatch, provider)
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
async def test_unapproved_or_cancelled_order_never_reaches_provider(
    monkeypatch, business_status, sync_status
):
    provider = Odoo()
    mod, local = wire(monkeypatch, provider)
    local.order["status"] = business_status
    local.status = sync_status
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == sync_status
    assert not provider.calls and not provider.heads and not provider.lines


@pytest.mark.parametrize("failure", ["empty", "supplier", "product", "line"])
async def test_real_run_wrapper_reports_procurement_unsent_rows(monkeypatch, failure):
    provider = Odoo(
        partners=0 if failure == "supplier" else 1,
        products=0 if failure == "product" else 1,
        fail="line" if failure == "line" else None,
    )
    mod, local = wire(monkeypatch, provider)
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
        call.args[:5]
        == ("erp_sync_run", "procurement", None, "synthetic-run", "failed")
        for call in mod.log_sync_record.await_args_list
    )
    assert local.status != "synced"


@pytest.mark.parametrize("business_status", ["approved", "draft"])
async def test_real_run_wrapper_succeeds_when_procurement_has_no_failed_rows(
    monkeypatch, business_status
):
    provider = Odoo()
    mod, local = wire(monkeypatch, provider)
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
async def test_pool_loss_after_schema_snapshot_does_not_report_success(
    monkeypatch, entity, method
):
    provider = Odoo()
    mod, local = wire(monkeypatch, provider)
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
async def test_conflicting_or_invalid_supplier_never_exports_order(
    monkeypatch, first, second
):
    provider = Odoo()
    mod, local = wire(monkeypatch, provider)
    local.items[0]["supplier"] = first
    local.items.append({**local.items[0], "supplier": second})
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "failed"
    assert not provider.calls and not provider.heads and not provider.lines


async def test_consistent_supplier_names_allow_multi_line_order(monkeypatch):
    provider = Odoo()
    mod, local = wire(monkeypatch, provider)
    local.items[0]["supplier"] = "Acme"
    local.items.append({**local.items[0], "supplier": " aCMe "})
    await mod.sync_procurement_orders_to_odoo()
    assert local.status == "synced"
    assert len(provider.heads) == 1 and len(provider.lines) == 2
