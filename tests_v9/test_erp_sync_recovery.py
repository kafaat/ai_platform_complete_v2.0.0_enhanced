"""ERP reads must not turn outages into empty-success or advance a cursor."""

from __future__ import annotations

import importlib.util
from datetime import UTC, datetime
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from freezegun import freeze_time

pytestmark = pytest.mark.unit
ROOT = Path(__file__).resolve().parents[1] / "services/odoo-bridge"


def load(name):
    spec = importlib.util.spec_from_file_location(f"review_{name}", ROOT / f"{name}.py")
    mod = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(mod)
    return mod


class Connection:
    def __init__(self):
        self.marker = datetime(2026, 9, 1, tzinfo=UTC)
        self.writes = []
        self.inside_transaction = False

    def transaction(self):
        connection = self

        class Transaction:
            async def __aenter__(self):
                self.before = connection.marker, list(connection.writes)
                connection.inside_transaction = True

            async def __aexit__(self, kind, value, traceback):
                if kind:
                    connection.marker, connection.writes = self.before
                connection.inside_transaction = False

        return Transaction()

    async def fetchrow(self, sql, *args):
        assert self.inside_transaction
        return {"last_sync_at": self.marker}

    async def execute(self, sql, *args):
        assert self.inside_transaction
        if "INSERT INTO odoo_sync_state" in sql:
            self.marker = args[2]
        else:
            self.writes.append((sql, args))

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


@pytest.mark.asyncio
@pytest.mark.parametrize("entity", ["products", "suppliers"])
async def test_real_provider_outage_rolls_back_cursor(entity, monkeypatch):
    provider_mod, runtime = load("erp_provider"), load("erp_runtime")
    provider = provider_mod.ERPNextProvider("https://erp.example.test", "synthetic", "synthetic")
    provider._client = SimpleNamespace(get=AsyncMock(side_effect=RuntimeError("outage")))
    conn = Connection()
    monkeypatch.setattr(runtime, "get_active_erp_provider", lambda: provider)
    monkeypatch.setattr(
        runtime, "get_pool", AsyncMock(return_value=SimpleNamespace(acquire=lambda: conn))
    )
    log = AsyncMock()
    monkeypatch.setattr(runtime, "log_sync_record", log)
    with pytest.raises(provider_mod.ERPReadUnavailable):
        await getattr(runtime, f"sync_{entity}")()
    assert conn.marker == datetime(2026, 9, 1, tzinfo=UTC)
    assert conn.writes == []
    log.assert_not_awaited()


@pytest.mark.asyncio
@pytest.mark.parametrize("response", [{}, {"data": None}, {"data": {}}, {"data": [3]}])
async def test_malformed_provider_body_is_not_empty_success(response):
    mod = load("erp_provider")
    provider = mod.ERPNextProvider("https://erp.example.test", "synthetic", "synthetic")
    provider._client = SimpleNamespace(
        get=AsyncMock(
            return_value=SimpleNamespace(raise_for_status=lambda: None, json=lambda: response)
        )
    )
    with pytest.raises(mod.ERPReadUnavailable):
        await provider.list_products()


@pytest.mark.asyncio
async def test_successful_empty_batch_uses_start_cursor_and_inclusive_filter(monkeypatch):
    mod, runtime = load("erp_provider"), load("erp_runtime")
    provider = mod.ERPNextProvider("https://erp.example.test", "synthetic", "synthetic")
    conn = Connection()
    monkeypatch.setattr(runtime, "get_active_erp_provider", lambda: provider)
    monkeypatch.setattr(
        runtime, "get_pool", AsyncMock(return_value=SimpleNamespace(acquire=lambda: conn))
    )
    monkeypatch.setattr(runtime, "log_sync_record", AsyncMock())
    with freeze_time("2026-09-13T10:00:00Z") as clock:
        monkeypatch.setattr(runtime, "datetime", datetime)

        async def fetch(*args, **kwargs):
            import json

            assert json.loads(kwargs["params"]["filters"])[0][1] == ">="
            clock.tick(90)
            return SimpleNamespace(raise_for_status=lambda: None, json=lambda: {"data": []})

        provider._client = SimpleNamespace(get=fetch)
        await runtime.sync_products()
    assert conn.marker == datetime(2026, 9, 13, 10, tzinfo=UTC)


@pytest.mark.asyncio
async def test_row_write_failure_preserves_cursor_and_rolls_back(monkeypatch):
    runtime = load("erp_runtime")
    conn = Connection()
    provider = SimpleNamespace(
        name="erpnext",
        list_products=AsyncMock(return_value=[{"external_id": "item-1", "cost": "not-a-number"}]),
    )
    monkeypatch.setattr(runtime, "get_active_erp_provider", lambda: provider)
    monkeypatch.setattr(
        runtime, "get_pool", AsyncMock(return_value=SimpleNamespace(acquire=lambda: conn))
    )
    with pytest.raises(ValueError):
        await runtime.sync_products()
    assert conn.marker == datetime(2026, 9, 1, tzinfo=UTC)
    assert conn.writes == []


# ── ERP-K-01 / ERP-K-02: field-cost export outcome, retry class and row claim ──
class CostLedger:
    """In-memory ``field_cost_ledger`` that honours the row-claim predicate and row locks."""

    def __init__(self, *ledger_ids):
        self.rows = {
            lid: {
                "ledger_id": lid,
                "odoo_sync_status": "pending",
                "odoo_entry_id": None,
                "total_cost_usd": 12.5,
                "category": "water",
                "item_name": "irrigation",
                "recorded_at": datetime(2026, 9, 1, tzinfo=UTC),
                "field_id": None,
                "tenant_id": None,
            }
            for lid in ledger_ids
        }
        self.locked: set = set()

    def connection(self):
        return CostConnection(self)


class CostConnection:
    def __init__(self, ledger):
        self.ledger = ledger
        self.held: set = set()

    def transaction(self):
        connection = self

        class Transaction:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *exc):
                connection.ledger.locked -= connection.held
                connection.held.clear()
                return False

        return Transaction()

    async def fetch(self, sql, *args):
        return [dict(r) for r in self.ledger.rows.values() if r["odoo_sync_status"] == "pending"]

    async def fetchrow(self, sql, *args):
        if "FOR UPDATE SKIP LOCKED" not in sql:
            raise AssertionError(f"unclaimed per-row read: {sql}")
        row = self.ledger.rows.get(args[0])
        if row is None or row["odoo_sync_status"] != "pending" or args[0] in self.ledger.locked:
            return None
        self.ledger.locked.add(args[0])
        self.held.add(args[0])
        return dict(row)

    async def execute(self, sql, *args):
        if "odoo_sync_status='synced'" in sql:
            self.ledger.rows[args[1]].update(odoo_sync_status="synced", odoo_entry_id=args[0])
        elif "odoo_sync_status='failed'" in sql:
            self.ledger.rows[args[0]]["odoo_sync_status"] = "failed"

    async def __aenter__(self):
        return self

    async def __aexit__(self, *args):
        return False


def _cost_runtime(monkeypatch, ledger, provider):
    runtime = load("erp_runtime")
    monkeypatch.setattr(runtime, "get_active_erp_provider", lambda: provider)
    monkeypatch.setattr(
        runtime,
        "get_pool",
        AsyncMock(return_value=SimpleNamespace(acquire=ledger.connection)),
    )
    log = AsyncMock()
    monkeypatch.setattr(runtime, "log_sync_record", log)
    monkeypatch.setattr(
        runtime,
        "erp_sync_schema_status",
        AsyncMock(return_value={"checked": True, "entities": {"costs": {"missing_tables": []}}}),
    )
    return runtime, log


@pytest.mark.asyncio
async def test_rejected_cost_row_fails_the_costs_step_instead_of_succeeding(monkeypatch):
    ledger = CostLedger("ledger-ok", "ledger-rejected")
    push = AsyncMock(side_effect=lambda cost: cost["ledger_id"] == "ledger-ok")
    runtime, _ = _cost_runtime(
        monkeypatch, ledger, SimpleNamespace(name="erpnext", push_field_cost=push)
    )

    result = await runtime.run_sync_job(
        "run-k01", [("costs", runtime.sync_field_costs_to_odoo)], trigger="test"
    )

    assert result["status"] == "failed", result
    assert result["steps"]["costs"] == {"status": "failed", "error": "FieldCostRowsFailed"}
    assert ledger.rows["ledger-ok"]["odoo_sync_status"] == "synced"
    assert ledger.rows["ledger-rejected"]["odoo_sync_status"] == "failed"


@pytest.mark.asyncio
async def test_missing_account_mapping_leaves_rows_pending_for_the_next_run(monkeypatch):
    ledger = CostLedger("ledger-1", "ledger-2")
    push = AsyncMock(side_effect=NotImplementedError("account mapping not configured"))
    provider = SimpleNamespace(name="erpnext", push_field_cost=push)
    runtime, log = _cost_runtime(monkeypatch, ledger, provider)

    result = await runtime.run_sync_job(
        "run-mapping", [("costs", runtime.sync_field_costs_to_odoo)], trigger="test"
    )

    assert result["steps"]["costs"]["status"] == "failed"
    # Nothing was sent, so nothing is marked failed: once the mapping is configured the
    # ordinary pending query retries these rows. One attempt, not one per row.
    assert {r["odoo_sync_status"] for r in ledger.rows.values()} == {"pending"}
    assert push.await_count == 1

    provider.push_field_cost = AsyncMock(return_value="ACC-JV-2026-00001")
    retry = await runtime.run_sync_job(
        "run-retry", [("costs", runtime.sync_field_costs_to_odoo)], trigger="test"
    )
    assert retry["status"] == "succeeded", retry
    assert {r["odoo_sync_status"] for r in ledger.rows.values()} == {"synced"}


@pytest.mark.asyncio
async def test_provider_receipt_is_stored_instead_of_a_ledger_echo(monkeypatch):
    ledger = CostLedger("ledger-1")
    push = AsyncMock(return_value="ACC-JV-2026-00042")
    runtime, _ = _cost_runtime(
        monkeypatch, ledger, SimpleNamespace(name="erpnext", push_field_cost=push)
    )

    await runtime.sync_field_costs_to_odoo()

    assert ledger.rows["ledger-1"]["odoo_entry_id"] == "erpnext:ACC-JV-2026-00042"


@pytest.mark.asyncio
async def test_overlapping_cost_exports_push_each_row_once(monkeypatch):
    import asyncio

    ledger = CostLedger("ledger-1")
    gate = asyncio.Event()
    calls = []

    async def slow_push(cost):
        calls.append(cost["ledger_id"])
        await gate.wait()
        return True

    runtime, _ = _cost_runtime(
        monkeypatch, ledger, SimpleNamespace(name="erpnext", push_field_cost=slow_push)
    )
    first = asyncio.ensure_future(runtime.sync_field_costs_to_odoo())
    await asyncio.sleep(0)
    second = asyncio.ensure_future(runtime.sync_field_costs_to_odoo())
    await asyncio.sleep(0)
    gate.set()
    await asyncio.gather(first, second)

    assert calls == ["ledger-1"]
    assert ledger.rows["ledger-1"]["odoo_sync_status"] == "synced"


@pytest.mark.asyncio
async def test_erpnext_push_returns_the_journal_entry_name():
    mod = load("erp_provider")
    provider = mod.ERPNextProvider(
        "https://erp.example.test",
        "synthetic",
        "synthetic",
        expense_account="Field Expense",
        credit_account="Cash",
        company="Synthetic Co",
    )
    response = SimpleNamespace(
        status_code=201, text="", json=lambda: {"data": {"name": "ACC-JV-2026-00007"}}
    )
    provider._client = SimpleNamespace(post=AsyncMock(return_value=response))
    provider._get_client = AsyncMock(return_value=provider._client)

    assert await provider.push_field_cost({"amount": 5, "ledger_id": "l-1"}) == "ACC-JV-2026-00007"
