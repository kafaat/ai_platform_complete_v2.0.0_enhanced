"""F-D11 — a recorded input deducts from a named inventory batch only behind its flag (live PG).

The farm ledger summed input quantities and never moved stock. The platform owns
``inventory_batches`` (``docs/architecture/db_ownership.yml``), so the deduction is a step of
``POST /api/v1/farm-ledger/operations`` itself: an input naming ``inventory_batch_id`` locks that
batch row, refuses on another tenant's batch, a different item or unit, or insufficient stock,
and deducts in the same transaction as the ledger record, under the ``Idempotency-Key``
receipt. ``FEATURE_LEDGER_INVENTORY_DEDUCTION`` is OFF by default; with it off nothing moves.

The router runs against the migrated schema through a pool that runs as a NOBYPASSRLS role,
so tenant isolation applies as in production. No stand-in connection.

Env: ``TEST_DATABASE_URL`` (owner DSN; a NOBYPASSRLS role is made for the pool when it is a
superuser). ``FARM_LEDGER_INVENTORY_CERTIFICATION_REQUIRED=1`` turns every skip into a failure.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from datetime import date, timedelta
from decimal import Decimal
from pathlib import Path

import pytest

CERTIFICATION_REQUIRED = os.getenv("FARM_LEDGER_INVENTORY_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
except ImportError:
    if CERTIFICATION_REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg", reason="asyncpg not installed")
pytest.importorskip("fastapi")

pytestmark = [pytest.mark.integration]

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
# The module connects as the schema owner and creates its own throwaway NOBYPASSRLS role for the
# request path. On its certifying CI step the owner comes from TEST_DATABASE_ADMIN_URL, so the
# step's TEST_DATABASE_URL never names a privileged role.
DSN = os.getenv("TEST_DATABASE_ADMIN_URL") or os.getenv(
    "TEST_DATABASE_URL", "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test"
)
TABLES = (
    "farms",
    "farm_operation_ledger",
    "farm_input_records",
    "inventory_items",
    "inventory_batches",
    "commands",
)
FLAG = "FEATURE_LEDGER_INVENTORY_DEDUCTION"


async def _probe() -> str:
    try:
        conn = await asyncpg.connect(DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        for table in TABLES:
            if await conn.fetchval("SELECT to_regclass($1)", f"public.{table}") is None:
                return f"schema not migrated ({table} missing)"
    finally:
        await conn.close()
    return ""


_WHY = asyncio.run(_probe())
if _WHY and CERTIFICATION_REQUIRED:
    raise RuntimeError(f"FARM_LEDGER_INVENTORY_CERTIFICATION_REQUIRED=1 but {_WHY}")
pytestmark.append(pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"))


def _platform():
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    import api.main as main
    from api.routers import farm_operations_ledger

    return main, farm_operations_ledger


def _user(tenant: str, role: str = "owner"):
    from core.canonical_schemas import UserRole, UserSchema

    return UserSchema(
        user_id=f"u-{uuid.uuid4().hex[:8]}", tenant_id=tenant, role=UserRole(role), name_ar="مالك"
    )


class Live:
    """Owner connection for seeding + a pool that runs as a NOBYPASSRLS role."""

    def __init__(self):
        self.tenant = str(uuid.uuid4())
        self.other_tenant = str(uuid.uuid4())
        tag = uuid.uuid4().hex[:10]
        self.farm_id = f"inv-farm-{tag}"
        self.item_id = f"inv-item-{tag}"
        self.batch_id = f"inv-batch-{tag}"
        self.foreign_item = f"inv-fitem-{tag}"
        self.foreign_batch = f"inv-fbatch-{tag}"
        self.role: str | None = None

    async def __aenter__(self):
        self.owner = await asyncpg.connect(DSN)
        if await self.owner.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
        ):
            self.role = f"inv_rls_{uuid.uuid4().hex[:10]}"
            await self.owner.execute(
                f'CREATE ROLE "{self.role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
                f'GRANT USAGE ON SCHEMA public TO "{self.role}";'
                f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{self.role}";'
                f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{self.role}";'
            )
        role = self.role

        async def setup(conn):
            if role:
                await conn.execute(f'SET ROLE "{role}"')

        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=2, setup=setup)
        o = self.owner
        await o.execute(
            "INSERT INTO farms (farm_id, tenant_id, name) VALUES ($1, $2::uuid, 'Inventory farm')",
            self.farm_id,
            self.tenant,
        )
        for item, batch, tenant in (
            (self.item_id, self.batch_id, self.tenant),
            (self.foreign_item, self.foreign_batch, self.other_tenant),
        ):
            await o.execute(
                "INSERT INTO inventory_items (item_id, tenant_id, category, name, unit)"
                " VALUES ($1, $2::uuid, 'fertilizer', 'Inventory item', 'kg')",
                item,
                tenant,
            )
            await o.execute(
                "INSERT INTO inventory_batches (batch_id, tenant_id, item_id, quantity, unit)"
                " VALUES ($1, $2::uuid, $3, 10, 'kg')",
                batch,
                tenant,
                item,
            )
        return self

    async def stock(self, batch_id: str | None = None) -> float:
        value = await self.owner.fetchval(
            "SELECT quantity FROM inventory_batches WHERE batch_id = $1", batch_id or self.batch_id
        )
        return float(value)

    async def operations(self) -> int:
        return await self.owner.fetchval(
            "SELECT count(*) FROM farm_operation_ledger WHERE farm_id = $1", self.farm_id
        )

    async def __aexit__(self, *exc):
        o = self.owner
        try:
            await o.execute(
                "DELETE FROM commands WHERE tenant_id = ANY($1::uuid[])",
                [self.tenant, self.other_tenant],
            )
            await o.execute("DELETE FROM farm_operation_ledger WHERE farm_id = $1", self.farm_id)
            await o.execute(
                "DELETE FROM inventory_items WHERE item_id = ANY($1::text[])",
                [self.item_id, self.foreign_item],
            )
            await o.execute("DELETE FROM farms WHERE farm_id = $1", self.farm_id)
        finally:
            await self.pool.close()
            if self.role:
                await o.execute(f'DROP OWNED BY "{self.role}"; DROP ROLE "{self.role}"')
            await o.close()


def _request(router, live, *, quantity=4.0, batch=None, status="completed", unit="kg", item=None):
    return router.OperationLedgerIn(
        operation_date=date.today(),
        operation_type="fertilization",
        farm_id=live.farm_id,
        status=status,
        inputs=[
            {
                "input_type": "fertilizer",
                "inventory_item_id": item,
                "inventory_batch_id": batch or live.batch_id,
                "quantity": quantity,
                "unit": unit,
            }
        ],
    )


def _run(monkeypatch, case, *, flag: bool):
    main, router = _platform()
    monkeypatch.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "true")
    if flag:
        monkeypatch.setenv(FLAG, "true")
    else:
        monkeypatch.delenv(FLAG, raising=False)

    async def body():
        async with Live() as live:
            monkeypatch.setattr(main, "_DB_POOL", live.pool)
            await case(live, router)

    asyncio.run(body())


def test_flag_off_records_the_operation_and_moves_no_stock(monkeypatch):
    async def case(live, router):
        out = await router.create_operation_ledger_record(
            _request(router, live), user=_user(live.tenant), idem=str(uuid.uuid4())
        )
        assert out["persisted"] is True
        assert out["inventory_deduction"] == {
            "applied": False,
            "flag": FLAG,
            "disabled_reason": "feature_flag_off",
            "receipts": [],
        }
        assert await live.stock() == 10.0

    _run(monkeypatch, case, flag=False)


def test_flag_on_deducts_the_named_batch_once_and_returns_a_receipt(monkeypatch):
    async def case(live, router):
        user = _user(live.tenant)
        key = str(uuid.uuid4())
        req = _request(router, live, item=live.item_id)
        first = await router.create_operation_ledger_record(req, user=user, idem=key)
        deduction = first["inventory_deduction"]
        assert deduction["applied"] is True
        assert deduction["receipts"] == [
            {
                "operation_id": first["operation_id"],
                "batch_id": live.batch_id,
                "item_id": live.item_id,
                "unit": "kg",
                "quantity_deducted": 4.0,
                "quantity_before": 10.0,
                "quantity_after": 6.0,
            }
        ]
        assert await live.stock() == 6.0
        assert (
            await live.owner.fetchval(
                "SELECT quantity FROM farm_input_records WHERE operation_id = $1",
                first["operation_id"],
            )
            == 4.0
        )

        replay = await router.create_operation_ledger_record(req, user=user, idem=key)
        assert replay == first  # the stored receipt, not a second deduction
        assert await live.stock() == 6.0
        assert await live.operations() == 1

    _run(monkeypatch, case, flag=True)


def test_flag_on_refuses_a_field_worker_before_any_write(monkeypatch):
    """Devin on #1587: logging an activity (worker) must not move stock (inventory:manage)."""
    from fastapi import HTTPException

    async def case(live, router):
        with pytest.raises(HTTPException) as caught:
            await router.create_operation_ledger_record(
                _request(router, live), user=_user(live.tenant, "worker"), idem=str(uuid.uuid4())
            )
        assert caught.value.status_code == 403
        assert caught.value.detail["reason"] == "inventory_deduction_requires_inventory_manage"
        assert (await live.stock(), await live.operations()) == (10.0, 0)

    _run(monkeypatch, case, flag=True)


def test_flag_on_without_idempotency_key_is_refused_before_any_write(monkeypatch):
    from fastapi import HTTPException

    async def case(live, router):
        with pytest.raises(HTTPException) as caught:
            await router.create_operation_ledger_record(
                _request(router, live), user=_user(live.tenant), idem=None
            )
        assert caught.value.status_code == 428
        assert (await live.stock(), await live.operations()) == (10.0, 0)

    _run(monkeypatch, case, flag=True)


@pytest.mark.parametrize(
    ("kwargs", "status", "reason"),
    [
        ({"quantity": 10.5}, 409, "inventory_batch_insufficient_stock"),
        ({"unit": "L"}, 409, "inventory_batch_unit_mismatch"),
        ({"item": "some-other-item"}, 409, "inventory_batch_item_mismatch"),
        ({"status": "planned"}, 409, "inventory_deduction_requires_completed_operation"),
    ],
)
def test_flag_on_refusals_write_nothing(monkeypatch, kwargs, status, reason):
    from fastapi import HTTPException

    async def case(live, router):
        with pytest.raises(HTTPException) as caught:
            await router.create_operation_ledger_record(
                _request(router, live, **kwargs), user=_user(live.tenant), idem=str(uuid.uuid4())
            )
        assert caught.value.status_code == status
        assert caught.value.detail["reason"] == reason
        assert (await live.stock(), await live.operations()) == (10.0, 0)

    _run(monkeypatch, case, flag=True)


def test_concurrent_deductions_cannot_overdraw_the_batch(monkeypatch):
    """Two keys racing for 6 of 10: the row lock serialises them, exactly one is refused."""
    from fastapi import HTTPException

    async def case(live, router):
        user = _user(live.tenant)
        results = await asyncio.gather(
            *(
                router.create_operation_ledger_record(
                    _request(router, live, quantity=6), user=user, idem=str(uuid.uuid4())
                )
                for _ in range(2)
            ),
            return_exceptions=True,
        )
        refused = [r for r in results if isinstance(r, HTTPException)]
        applied = [r for r in results if isinstance(r, dict)]
        assert len(applied) == 1 and len(refused) == 1, results
        assert refused[0].detail["reason"] == "inventory_batch_insufficient_stock"
        assert (await live.stock(), await live.operations()) == (4.0, 1)

    _run(monkeypatch, case, flag=True)


def test_another_tenants_batch_is_not_found_and_untouched(monkeypatch):
    from fastapi import HTTPException

    async def case(live, router):
        with pytest.raises(HTTPException) as caught:
            await router.create_operation_ledger_record(
                _request(router, live, batch=live.foreign_batch),
                user=_user(live.tenant),
                idem=str(uuid.uuid4()),
            )
        assert caught.value.status_code == 404
        assert caught.value.detail["reason"] == "inventory_batch_not_found_for_tenant"
        assert await live.stock(live.foreign_batch) == 10.0
        assert await live.operations() == 0

    _run(monkeypatch, case, flag=True)


def test_preview_with_every_flag_on_writes_nothing(monkeypatch):
    async def case(live, router):
        monkeypatch.setenv("FEATURE_OPERATION_LEDGER_AUTOWRITE", "true")
        monkeypatch.setenv("FEATURE_LEDGER_INVENTORY_SYNC", "true")
        req = router.OperationEventIn(
            occurred_on=date.today(),
            operation_type="fertilization",
            farm_id=live.farm_id,
            inputs=[
                {
                    "resource_type": "fertilizer",
                    "quantity": 4,
                    "unit": "kg",
                    "inventory_item_id": live.item_id,
                }
            ],
        )
        out = await router.operation_autowrite_preview(req, user=_user(live.tenant))
        assert (out["persisted"], out["would_persist"]) == (False, False)
        assert (await live.stock(), await live.operations()) == (10.0, 0)

    _run(monkeypatch, case, flag=True)


def test_item_stock_converts_metric_batches_and_preserves_legacy_rows(monkeypatch):
    async def case(live, _router):
        import httpx
        from api import main

        monkeypatch.setitem(
            main.app.dependency_overrides, main.get_current_user, lambda: _user(live.tenant)
        )
        await live.owner.execute(
            "UPDATE inventory_items SET reorder_level = 3 WHERE item_id = $1", live.item_id
        )
        await live.owner.execute(
            "UPDATE inventory_batches SET quantity = 1 WHERE batch_id = $1", live.batch_id
        )
        path = "/api/v1/inventory/items"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            batch = await client.post(
                f"{path}/{live.item_id}/batches", json={"quantity": 1000, "unit": "g"}
            )
            assert batch.status_code == 201, batch.text
            for params in ({}, {"unit_breakdown": True}):
                result = await client.get(path, params=params)
                assert result.status_code == 200, result.text
                (item,) = result.json()
                assert (
                    item["item_id"],
                    item["total_quantity"],
                    item["unit"],
                    item["low_stock"],
                ) == (live.item_id, 2.0, "kg", True)
                if params:
                    assert {q["unit"]: q["quantity"] for q in item["quantities_by_unit"]} == {
                        "kg": 1,
                        "g": 1000,
                    }
            stored = await live.owner.fetchrow(
                "SELECT quantity, unit FROM inventory_batches WHERE batch_id = $1",
                batch.json()["batch_id"],
            )
            assert (stored["quantity"], stored["unit"]) == (1000, "g")

    _run(monkeypatch, case, flag=False)


def test_item_stock_discloses_incompatible_units_without_guessing(monkeypatch):
    async def case(live, _router):
        import httpx
        from api import main

        monkeypatch.setitem(
            main.app.dependency_overrides, main.get_current_user, lambda: _user(live.tenant)
        )
        path = "/api/v1/inventory/items"
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=main.app), base_url="http://test"
        ) as client:
            # A supplier's sack has no known mass. Preserve that record, including for older data.
            batch = await client.post(
                f"{path}/{live.item_id}/batches", json={"quantity": 1, "unit": "كيس"}
            )
            assert batch.status_code == 201, batch.text
            # Deployed clients call without unit_breakdown: the uncertainty stays on this item
            # (null total, null low_stock, explicit flag) and the catalogue is still served.
            legacy = await client.get(path)
            assert legacy.status_code == 200, legacy.text
            (old_view,) = legacy.json()
            assert old_view["item_id"] == live.item_id
            assert old_view["total_quantity"] is None and old_view["low_stock"] is None
            assert old_view["unit_conversion_unavailable"] is True
            assert "quantities_by_unit" not in old_view
            result = await client.get(path, params={"unit_breakdown": True})
            assert result.status_code == 200, result.text
            (item,) = result.json()
            assert item["total_quantity"] is None and item["low_stock"] is None
            assert {q["unit"]: q["quantity"] for q in item["quantities_by_unit"]} == {
                "kg": 10,
                "كيس": 1,
            }

    _run(monkeypatch, case, flag=False)


def test_item_stock_sums_inherited_and_unlisted_units_and_empty_items(monkeypatch):
    async def case(live, _router):
        from api.routers.inventory import list_inventory_items

        await live.owner.execute(
            "UPDATE inventory_items SET unit='كيس' WHERE item_id=$1", live.item_id
        )
        await live.owner.execute(
            "UPDATE inventory_batches SET unit=NULL WHERE batch_id=$1", live.batch_id
        )
        items = await list_inventory_items(_user(live.tenant), unit_breakdown=True)
        assert len(items) == 1 and items[0]["total_quantity"] == 10
        assert items[0]["quantities_by_unit"] == [{"unit": "كيس", "quantity": 10}]

        await live.owner.execute("DELETE FROM inventory_batches WHERE batch_id=$1", live.batch_id)
        (item,) = await list_inventory_items(_user(live.tenant), unit_breakdown=True)
        assert item["total_quantity"] == 0 and item["low_stock"] is False
        assert item["quantities_by_unit"] == []

    _run(monkeypatch, case, flag=False)


def test_batch_command_scope_and_revision_conflicts(monkeypatch):
    from fastapi import HTTPException

    async def case(live, _router):
        from api.inventory_models import InventoryBatchHoldRequest
        from api.routers.inventory import add_inventory_batch

        user = _user(live.tenant)

        async def change(action, revision, batch=None, item=None):
            req = InventoryBatchHoldRequest(
                action=action,
                expected_revision=revision,
                batch_id=batch or live.batch_id,
                reason="review",
            )
            return await add_inventory_batch(
                item or live.item_id, req, idem=str(uuid.uuid4()), user=user
            )

        async def snapshot():
            return await live.owner.fetch(
                """SELECT batch_id, on_hold, hold_revision, hold_reason, hold_actor, hold_changed_at, quantity
                   FROM inventory_batches WHERE batch_id IN ($1, $2) ORDER BY batch_id""",
                live.batch_id,
                live.foreign_batch,
            )

        async def refused(action, revision, status, reason, **scope):
            before = await snapshot()
            with pytest.raises(HTTPException) as rejected:
                await change(action, revision, **scope)
            assert (rejected.value.status_code, rejected.value.detail) == (status, reason)
            assert await snapshot() == before

        missing = "inventory_batch_not_found_for_tenant"
        await refused("hold", 0, 404, missing, batch="unknown")
        await refused("hold", 0, 404, missing, item=live.foreign_item)
        await refused("hold", 0, 404, missing, batch=live.foreign_batch, item=live.foreign_item)
        await refused("hold", 1, 409, "inventory_hold_stale_revision")
        await refused("release", 0, 409, "inventory_hold_unchanged")
        for revision, action in enumerate(("hold", "release")):
            receipt = await change(action, revision)
            assert receipt == {
                "batch_id": live.batch_id,
                "item_id": live.item_id,
                "hold_revision": revision + 1,
                "on_hold": action == "hold",
            }
            row = next(r for r in await snapshot() if r["batch_id"] == live.batch_id)
            assert row["hold_actor"] == user.user_id and row["hold_reason"] == "review"
            assert row["hold_changed_at"] and row["hold_revision"] == revision + 1
            assert row["on_hold"] is receipt["on_hold"]
            await refused(action, revision + 1, 409, "inventory_hold_unchanged")

    _run(monkeypatch, case, flag=True)


def test_return_restores_expired_held_stock_without_reopening_consumption(monkeypatch):
    async def case(live, _router):
        from api.platform_runtime import tenant_connection
        from core import farm_operations_ledger as ledger

        await live.owner.execute(
            """UPDATE inventory_batches SET expiry_date=CURRENT_DATE-1, on_hold=true,
                   hold_revision=1, hold_reason='review', hold_actor='qa', hold_changed_at=now()
               WHERE batch_id=$1""",
            live.batch_id,
        )
        line = ledger.InventoryDeductionLine(live.batch_id, live.item_id, "kg", Decimal("2"))
        async with tenant_connection(_user(live.tenant)) as conn:
            result = await ledger.apply_inventory_return(
                conn, tenant_id=live.tenant, operation_id="correction", line=line
            )
            assert (result["quantity_before"], result["quantity_after"]) == (10, 12)
            with pytest.raises(ledger.InventoryDeductionRefused) as refused:
                await ledger.apply_inventory_deduction(
                    conn,
                    tenant_id=live.tenant,
                    operation_id="consume",
                    operation_date=date.today(),
                    plan=[line],
                )
            assert refused.value.detail["reason"] == "inventory_batch_on_hold"
        assert await live.stock() == 12

    _run(monkeypatch, case, flag=True)


def test_backdated_operation_requires_stock_received_by_execution(monkeypatch):
    from datetime import timedelta

    from fastapi import HTTPException

    async def case(live, router):
        received = await live.owner.fetchval(
            "UPDATE inventory_batches SET received_at=CURRENT_DATE-7 WHERE batch_id=$1 RETURNING received_at",
            live.batch_id,
        )
        user = _user(live.tenant)
        req = _request(router, live, item=live.item_id)

        async def deduct(day, key):
            return await router.create_operation_ledger_record(
                req.model_copy(update={"operation_date": day}), user=user, idem=key
            )

        async def trace_count():
            trace = await router.list_operation_ledger_records(
                user=user, date_from=None, date_to=None, inventory_batch_id=live.batch_id
            )
            return trace["total"]

        before = received - timedelta(days=1)
        with pytest.raises(HTTPException) as exc:
            await deduct(before, str(uuid.uuid4()))
        assert exc.value.status_code == 409
        assert exc.value.detail["reason"] == "inventory_batch_not_received"
        assert (await live.stock(), await live.operations(), await trace_count()) == (10, 0, 0)

        key = str(uuid.uuid4())
        receipt = await deduct(received, key)
        assert receipt == await deduct(received, key)
        with pytest.raises(HTTPException) as conflict:
            await deduct(before, key)
        assert conflict.value.status_code == 409
        assert (await live.stock(), await live.operations(), await trace_count()) == (6, 1, 1)

    _run(monkeypatch, case, flag=True)


def test_disposition_and_expiry_rollback(monkeypatch):
    from fastapi import HTTPException

    async def case(live, router):
        from api.inventory_models import InventoryBatchHoldRequest
        from api.routers.inventory import add_inventory_batch

        user = _user(live.tenant)

        async def disposition(action, revision, key):
            body = InventoryBatchHoldRequest(
                action=action, expected_revision=revision, batch_id=live.batch_id, reason="review"
            )
            return await add_inventory_batch(live.item_id, body, idem=key, user=user)

        async def debit():
            return await router.create_operation_ledger_record(
                _request(router, live), user=user, idem=str(uuid.uuid4())
            )

        key = str(uuid.uuid4())
        receipt = await disposition("hold", 0, key)
        assert receipt["hold_revision"] == 1
        assert receipt == await disposition("hold", 0, key)
        with pytest.raises(HTTPException) as held:
            await debit()
        assert held.value.detail["reason"] == "inventory_batch_on_hold"
        await live.owner.execute(
            "UPDATE inventory_batches SET expiry_date=CURRENT_DATE+1 WHERE batch_id=$1",
            live.batch_id,
        )
        with pytest.raises(HTTPException) as held_before_expiry:
            await debit()
        assert held_before_expiry.value.detail["reason"] == "inventory_batch_on_hold"
        with pytest.raises(HTTPException) as stale:
            await disposition("release", 0, str(uuid.uuid4()))
        assert stale.value.status_code == 409
        assert (await disposition("release", 1, str(uuid.uuid4())))["hold_revision"] == 2
        await live.owner.execute(
            "UPDATE inventory_batches SET expiry_date=CURRENT_DATE-1 WHERE batch_id=$1",
            live.batch_id,
        )
        with pytest.raises(HTTPException) as expired:
            await debit()
        assert expired.value.detail["reason"] == "inventory_batch_expired"
        assert (await live.stock(), await live.operations()) == (10.0, 0)
        from api.routers.inventory import list_inventory_items

        await live.owner.execute(
            "UPDATE inventory_batches SET received_at=CURRENT_DATE+1, expiry_date=CURRENT_DATE+2 WHERE batch_id=$1",
            live.batch_id,
        )
        (item,) = await list_inventory_items(user, unit_breakdown=True)
        assert item["total_quantity"] == 0
        with pytest.raises(HTTPException) as future:
            await debit()
        assert future.value.detail["reason"] == "inventory_batch_not_received"
        assert (await live.stock(), await live.operations()) == (10.0, 0)
        await live.owner.execute(
            "UPDATE inventory_batches SET received_at=CURRENT_DATE, expiry_date=CURRENT_DATE WHERE batch_id=$1",
            live.batch_id,
        )
        await debit()
        assert (await live.stock(), await live.operations()) == (6.0, 1)

    _run(monkeypatch, case, flag=True)


def test_deduction_waits_for_concurrent_hold(monkeypatch):
    from fastapi import HTTPException

    async def case(live, router):
        async with live.owner.transaction():
            await live.owner.execute(
                """UPDATE inventory_batches SET on_hold=true, hold_reason='review',
                     hold_actor='qa',hold_changed_at=now(),hold_revision=1 WHERE batch_id=$1""",
                live.batch_id,
            )
            task = asyncio.create_task(
                router.create_operation_ledger_record(
                    _request(router, live), user=_user(live.tenant), idem=str(uuid.uuid4())
                )
            )
            for _ in range(200):
                blocked = await live.owner.fetchval(
                    "SELECT EXISTS(SELECT 1 FROM pg_stat_activity "
                    "WHERE pg_backend_pid() = ANY(pg_blocking_pids(pid)))"
                )
                if blocked or task.done():
                    break
                await asyncio.sleep(0.025)
        with pytest.raises(HTTPException) as held:
            await asyncio.wait_for(task, timeout=10)
        assert blocked and held.value.detail["reason"] == "inventory_batch_on_hold"
        assert (await live.stock(), await live.operations()) == (10.0, 0)

    _run(monkeypatch, case, flag=True)


def test_labelled_receipt_and_expiring_metadata(monkeypatch):
    from datetime import timedelta

    from fastapi import HTTPException

    async def case(live, router):
        from api.inventory_models import (
            InventoryBatchRequest,
            InventoryItemRequest,
            InventorySupplierReview,
        )
        from api.routers.inventory import (
            add_inventory_batch,
            create_inventory_item,
            list_expiring_batches,
            list_inventory_items,
        )

        user = _user(live.tenant)
        composition = {
            "formulation": "SC",
            "active_ingredients": [
                {"name": "test A", "concentration": 1.25, "unit": "g/L"},
                {"name": "test B", "concentration": 2.5, "unit": "g/L"},
            ],
        }
        item = InventoryItemRequest(category="pesticide", name="test", composition=composition)
        key = str(uuid.uuid4())
        created = await create_inventory_item(item, idem=key, user=user)
        item_id = created["item_id"]
        supplier_id = uuid.uuid4()
        try:
            assert created == await create_inventory_item(item, idem=key, user=user)
            catalogue = await list_inventory_items(user)
            assert (
                next(c for c in catalogue if c["item_id"] == item_id)["composition"] == composition
            )
            today = date.today()
            body = InventoryBatchRequest(
                quantity=5,
                batch_code="T1",
                supplier="supplier",
                expiry_date=(today + timedelta(days=5)).isoformat(),
            )
            with pytest.raises(HTTPException) as err:
                await add_inventory_batch(item_id, body, idem=None, user=user)
            assert err.value.detail == "inventory_pesticide_trace_required"
            body.production_date = today.isoformat()
            with pytest.raises(HTTPException) as missing:
                await add_inventory_batch(item_id, body, idem=str(uuid.uuid4()), user=user)
            assert (missing.value.status_code, missing.value.detail) == (
                422,
                "inventory_supplier_id_required",
            )
            await live.owner.execute(
                "INSERT INTO market_suppliers (supplier_id,tenant_id,name) VALUES ($1,$2::uuid,'supplier')",
                supplier_id,
                live.tenant,
            )
            approval = InventorySupplierReview(
                action="approve_supplier",
                supplier_id=supplier_id,
                approval_ref="labelled",
                approved_from=today - timedelta(days=1),
                approved_until=today + timedelta(days=1),
                expected_revision=0,
            )
            await create_inventory_item(approval, idem=str(uuid.uuid4()), user=user)
            body.supplier_id = supplier_id
            key = str(uuid.uuid4())
            batch = await add_inventory_batch(item_id, body, idem=key, user=user)
            assert batch == await add_inventory_batch(item_id, body, idem=key, user=user)
            rows = await list_expiring_batches(days=10, user=user)
            (row,) = [r for r in rows if r["item_id"] == item_id]
            assert row["production_date"] == body.production_date and row["batch_code"] == "T1"
            assert row["supplier_verified"] is True
            assert row["hold_revision"] == 0 and row["on_hold"] is False
            assert "supplier" not in row
        finally:
            await live.owner.execute("DELETE FROM inventory_items WHERE item_id=$1", item_id)
            await live.owner.execute(
                "DELETE FROM market_suppliers WHERE supplier_id=$1", supplier_id
            )

    _run(monkeypatch, case, flag=True)


def test_trace_inventory_receipts(monkeypatch):
    from fastapi import HTTPException

    async def case(live, router):
        owner = _user(live.tenant)

        async def trace(batch, user=owner, farm=None, **filters):
            args = dict(
                user=user, inventory_batch_id=batch, farm_id=farm, date_from=None, date_to=None
            )
            return await router.list_operation_ledger_records(**(args | filters))

        for bad, other, reason in (
            ("  ", {}, "invalid_inventory_batch_id"),
            ("x" * 51, {}, "invalid_inventory_batch_id"),
            (live.batch_id, {"nursery_batch_id": "nursery"}, "mixed_nursery_and_inventory_filters"),
        ):
            with pytest.raises(HTTPException) as invalid:
                await trace(bad, **other)
            assert (invalid.value.status_code, invalid.value.detail) == (422, reason)
        with monkeypatch.context() as offline:
            offline.setattr(router.platform_runtime, "_DB_POOL", None)
            with pytest.raises(HTTPException) as unavailable:
                await trace(live.batch_id)
            assert (unavailable.value.status_code, unavailable.value.detail) == (
                503,
                "inventory_trace_unavailable",
            )
        unbound = _request(router, live).model_copy(update={"farm_id": None})
        with pytest.raises(HTTPException) as missing_scope:
            await router.create_operation_ledger_record(unbound, user=owner, idem=str(uuid.uuid4()))
        assert (missing_scope.value.status_code, missing_scope.value.detail) == (
            422,
            "field_or_production_unit_or_farm_required",
        )
        assert (await live.stock(), await live.operations()) == (10, 0)
        assert not (await trace(live.batch_id))["entries"]
        with pytest.raises(HTTPException) as denied:
            await trace(live.batch_id, _user(live.tenant, "worker"))
        assert denied.value.status_code == 403
        receipt = await router.create_operation_ledger_record(
            _request(router, live), user=owner, idem=str(uuid.uuid4())
        )
        out = await trace(live.batch_id, farm=live.farm_id)
        assert not out["truncated"] and out["total"] == 1
        (entry,) = out["entries"]
        assert entry["operation_id"] == receipt["operation_id"]
        assert float(entry["deducted"]) == 4
        assert (await trace(live.batch_id, date_from=date.today()))["entries"] == out["entries"]
        for filters in (
            {"season_id": "other"},
            {"task_id": uuid.uuid4()},
            {"date_from": date.today() + timedelta(days=1)},
        ):
            assert not (await trace(live.batch_id, **filters))["entries"]
        async with router.tenant_connection(owner) as conn:
            filtered = await router.ledger_core.fetch_operation_records(
                conn,
                tenant_id=live.tenant,
                visible_operation_sql=router.on_visible_operation("farm_operation_ledger"),
                field_id="other",
                task_id=None,
                season_id=None,
                date_range=(None, None),
                inventory_batch_id=live.batch_id,
                farm_id=live.farm_id,
            )
        assert not filtered["entries"]
        assert not (await trace(live.batch_id, farm="other"))["entries"]
        assert not (await trace(live.batch_id, _user(live.other_tenant)))["entries"]
        assert not (await trace(live.foreign_batch))["entries"]
        assert await live.stock() == 6.0

    _run(monkeypatch, case, flag=True)


def test_inventory_trace_continues_across_ties_without_replaying_newer_rows(monkeypatch):
    from fastapi import HTTPException

    async def case(live, router):
        owner = _user(live.tenant)

        async def seed(first, last):
            # Cross the boundary within a timestamp tie, then across both older
            # timestamps and earlier operation dates. Row 504 has no valid receipt.
            await live.owner.execute(
                """
                WITH operations AS (
                    INSERT INTO farm_operation_ledger
                        (operation_id, tenant_id, farm_id, operation_type, operation_date, created_at)
                    SELECT $1::text || '-' || lpad(i::text, 3, '0'), $2::uuid, $1, 'fertilization',
                           date '2026-01-02' - CASE WHEN i = 503 THEN 1 ELSE 0 END,
                           timestamptz '2026-01-03 00:00:00.123456+00'
                               - CASE WHEN i = 502 THEN interval '1 sec' ELSE interval '0' END
                      FROM generate_series($3::int, $4::int) AS i
                    RETURNING operation_id, tenant_id
                )
                INSERT INTO commands
                    (command_id, command_type, actor_id, tenant_id, payload, source, status, result)
                SELECT gen_random_uuid(), 'farm_ledger.operation.create', 'tester', tenant_id, '{}',
                       'web', CASE WHEN operation_id LIKE '%-504' THEN 'failed' ELSE 'succeeded' END,
                       jsonb_build_object(
                           'operation_id', operation_id,
                           'inventory_deduction', jsonb_build_object(
                               'applied', true, 'receipts', jsonb_build_array(jsonb_build_object(
                                   'operation_id', operation_id, 'batch_id', $5::text,
                                   'item_id', $6::text, 'quantity_deducted', 1, 'unit', 'kg'
                               ))
                           )
                       )
                  FROM operations
                """,
                live.farm_id,
                live.tenant,
                first,
                last,
                live.batch_id,
                live.item_id,
            )

        async def trace(cursor=None, **changes):
            params = dict(
                user=owner,
                inventory_batch_id=live.batch_id,
                farm_id=live.farm_id,
                date_from=None,
                date_to=None,
                inventory_cursor=cursor,
            )
            return await router.list_operation_ledger_records(**(params | changes))

        await seed(1, 504)
        first = await trace()
        assert first["truncated"] and first["total"] == 500
        cursor = first["next_inventory_cursor"]
        assert isinstance(cursor, str) and cursor
        await seed(0, 0)  # sorts before page one, so OFFSET would repeat row 500
        second = await trace(cursor)
        assert not second["truncated"] and second["total"] == 3
        assert "next_inventory_cursor" not in second
        assert [r["operation_id"] for r in first["entries"] + second["entries"]] == [
            f"{live.farm_id}-{i:03}" for i in range(1, 504)
        ]

        for changes in (
            {"user": _user(live.other_tenant)},
            {"farm_id": None},
            {"inventory_batch_id": live.foreign_batch},
            {"inventory_batch_id": None},
            {"date_to": date(2026, 1, 2)},
            {"inventory_cursor": "!invalid!"},
            {"inventory_cursor": "x" * 8192},
        ):
            with pytest.raises(HTTPException) as invalid:
                await trace(cursor, **changes)
            assert invalid.value.status_code == 422
            assert invalid.value.detail == "invalid_inventory_cursor"
        with pytest.raises(HTTPException) as denied:
            await trace(cursor, user=_user(live.tenant, "worker"))
        assert denied.value.status_code == 403

    _run(monkeypatch, case, flag=True)


def test_supplier_approval_replay_and_revocation_gate_new_receipts(monkeypatch):
    from datetime import timedelta

    from fastapi import HTTPException

    async def case(live, _router):
        from api.inventory_models import InventoryBatchRequest, InventorySupplierReview
        from api.routers.inventory import add_inventory_batch, create_inventory_item

        user = _user(live.tenant)
        supplier_id = await live.owner.fetchval(
            "INSERT INTO market_suppliers (tenant_id, name) VALUES ($1::uuid, 'Approved supplier') RETURNING supplier_id",
            live.tenant,
        )
        today = await live.owner.fetchval("SELECT CURRENT_DATE")
        approval = InventorySupplierReview(
            action="approve_supplier",
            supplier_id=supplier_id,
            approval_ref="ref-A",
            approved_from=today - timedelta(days=1),
            approved_until=today + timedelta(days=1),
            expected_revision=0,
        )
        receipt = InventoryBatchRequest(
            quantity=2, supplier_id=supplier_id, received_at=today.isoformat()
        )

        async def receive(key):
            return await add_inventory_batch(live.item_id, receipt, idem=key, user=user)

        try:
            with pytest.raises(HTTPException) as refused:
                await receive(str(uuid.uuid4()))
            assert refused.value.status_code == 409
            key = str(uuid.uuid4())
            with pytest.raises(HTTPException) as denied:
                await create_inventory_item(approval, idem=key, user=_user(live.tenant, "worker"))
            assert denied.value.status_code == 403
            with pytest.raises(HTTPException) as no_key:
                await create_inventory_item(approval, idem=None, user=user)
            assert (no_key.value.status_code, no_key.value.detail) == (
                428,
                "inventory_supplier_requires_idempotency_key",
            )
            approved = await create_inventory_item(approval, idem=key, user=user)
            assert approved == {
                "action": "approve_supplier",
                "revision": 1,
                "supplier_id": str(supplier_id),
            }
            assert approved == await create_inventory_item(approval, idem=key, user=user)
            with pytest.raises(HTTPException) as conflict:
                await create_inventory_item(approval, idem=str(uuid.uuid4()), user=user)
            assert (conflict.value.status_code, conflict.value.detail) == (
                409,
                "inventory_supplier_review_conflict",
            )
            receive_key = str(uuid.uuid4())
            accepted = await receive(receive_key)
            assert accepted["supplier_verified"] is True
            assert (
                await live.owner.fetchval(
                    "SELECT supplier FROM inventory_batches WHERE batch_id=$1", accepted["batch_id"]
                )
                == "Approved supplier"
            )
            revocation = InventorySupplierReview(
                action="revoke_supplier",
                supplier_id=supplier_id,
                approval_ref="ref-B",
                expected_revision=1,
            )
            await create_inventory_item(revocation, idem=str(uuid.uuid4()), user=user)
            with pytest.raises(HTTPException) as revoked:
                await receive(str(uuid.uuid4()))
            assert revoked.value.status_code == 409
            assert accepted == await receive(receive_key)
            assert (
                await live.owner.fetchval(
                    "SELECT count(*) FROM inventory_batches WHERE item_id=$1", live.item_id
                )
                == 2
            )
            legacy = await add_inventory_batch(
                live.item_id,
                InventoryBatchRequest(quantity=1, supplier="Approved supplier"),
                idem=str(uuid.uuid4()),
                user=user,
            )
            assert legacy["supplier_verified"] is False
        finally:
            await live.owner.execute("DELETE FROM inventory_batches WHERE item_id=$1", live.item_id)
            await live.owner.execute(
                "DELETE FROM market_suppliers WHERE supplier_id=$1", supplier_id
            )

    _run(monkeypatch, case, flag=True)


def test_lab_evidence_tenant_scope_failure_then_pass_requires_explicit_release(monkeypatch):
    from fastapi import HTTPException

    async def case(live, router):
        from api.inventory_models import InventoryBatchHoldRequest
        from api.routers.inventory import add_inventory_batch

        owner = _user(live.tenant)
        today = (await live.owner.fetchval("SELECT CURRENT_DATE")).isoformat()
        docs = [str(uuid.uuid4()) for _ in range(4)]

        async def change(
            action, revision, index=None, result=None, key=None, user=owner, sampled=today
        ):
            evidence = (
                {}
                if index is None
                else {
                    "lab_evidence": {
                        "doc_id": docs[index],
                        "version": 1,
                        "laboratory": "QA",
                        "sample_id": f"sample-{index}",
                        "sampled_on": sampled,
                        "reported_on": today,
                        "result": result,
                    }
                }
            )
            body = InventoryBatchHoldRequest(
                batch_id=live.batch_id,
                reason="review",
                action=action,
                expected_revision=revision,
                **evidence,
            )
            return await add_inventory_batch(
                live.item_id, body, idem=key or str(uuid.uuid4()), user=user
            )

        try:
            await live.owner.executemany(
                """INSERT INTO documents (doc_id, tenant_id, category, title, storage_ref)
                   VALUES ($1::text, $2::uuid, 'lab_result', 'QA report', $1::text)""",
                [(docs[0], live.other_tenant), *((doc, live.tenant) for doc in docs[1:])],
            )
            with pytest.raises(HTTPException) as denied:
                await change("record_lab", 0, 1, "fail", user=_user(live.tenant, "worker"))
            assert denied.value.status_code == 403
            from api.routers import inventory

            with monkeypatch.context() as denied_doc:
                original = inventory.has_permission
                denied_doc.setattr(
                    inventory,
                    "has_permission",
                    lambda u, perm: (
                        perm != inventory.Permission.DOCUMENT_VIEW and original(u, perm)
                    ),
                )
                with pytest.raises(HTTPException) as unreadable:
                    await change("record_lab", 0, 1, "pass")
                assert (unreadable.value.status_code, unreadable.value.detail) == (
                    403,
                    "inventory_document_view_required",
                )
            with pytest.raises(HTTPException) as foreign:
                await change("record_lab", 0, 0, "pass")
            assert foreign.value.status_code == 422
            key = str(uuid.uuid4())
            failed = await change("record_lab", 0, 1, "fail", key)
            assert failed["on_hold"]
            assert failed == await change("record_lab", 0, 1, "fail", key)
            with pytest.raises(HTTPException) as rejected:
                await change("release", 1)
            assert (
                rejected.value.status_code == 409
                and rejected.value.detail == "inventory_lab_release_blocked"
            )
            with pytest.raises(HTTPException) as reused:
                await change("record_lab", 1, 1, "pass")
            assert (reused.value.status_code, reused.value.detail) == (
                409,
                "inventory_lab_report_already_used",
            )
            with pytest.raises(HTTPException) as older:
                await change(
                    "record_lab",
                    1,
                    2,
                    "pass",
                    sampled=(date.fromisoformat(today) - timedelta(days=1)).isoformat(),
                )
            assert (older.value.status_code, older.value.detail) == (
                409,
                "inventory_lab_older_report",
            )
            passed = await change("record_lab", 1, 2, "pass")
            assert passed["on_hold"]
            assert (
                await live.owner.fetchval(
                    "SELECT jsonb_array_length(lab_reports) FROM inventory_batches WHERE batch_id=$1",
                    live.batch_id,
                )
                == 2
            )
            with pytest.raises(HTTPException) as blocked:
                await router.create_operation_ledger_record(
                    _request(router, live), user=owner, idem=str(uuid.uuid4())
                )
            assert blocked.value.detail["reason"] == "inventory_batch_on_hold"
            with pytest.raises(HTTPException) as denied:
                await change("release", 2, user=_user(live.tenant, "worker"))
            assert denied.value.status_code == 403
            await live.owner.execute("UPDATE documents SET version=2 WHERE doc_id=$1", docs[2])
            with pytest.raises(HTTPException) as stale:
                await change("release", 2)
            assert (stale.value.status_code, stale.value.detail) == (
                422,
                "inventory_lab_document_unavailable",
            )
            await change("record_lab", 2, 3, "pass")
            released = await change("release", 3)
            assert not released["on_hold"]
            await router.create_operation_ledger_record(
                _request(router, live), user=owner, idem=str(uuid.uuid4())
            )
            assert (await live.stock(), await live.operations()) == (6.0, 1)
        finally:
            await live.owner.execute("DELETE FROM documents WHERE doc_id = ANY($1::text[])", docs)

    _run(monkeypatch, case, flag=True)


def test_lab_artifact_matches_exact_assay_and_invalidates_stock_and_field_use(monkeypatch):
    """Same metadata, different bytes. Exercise the authority table under real RLS."""
    from hashlib import sha256

    from fastapi import HTTPException

    async def case(live, router):
        from api.inventory_models import InventoryBatchHoldRequest, InventoryLabEvidence
        from api.routers.inventory import (
            add_inventory_batch,
            list_expiring_batches,
            list_inventory_items,
        )

        actor = _user(live.tenant)
        today = (await live.owner.fetchval("SELECT CURRENT_DATE")).isoformat()
        doc = str(uuid.uuid4())
        body = b"QA sample 23: reported assay"
        evidence = InventoryLabEvidence(
            doc_id=doc,
            version=1,
            laboratory="lab",
            sample_id="23",
            sampled_on=today,
            reported_on=today,
            result="pass",
        )
        report = evidence.model_copy(update={"content_sha256": sha256(body).hexdigest()})

        async def change(action, revision, proof=None):
            req = InventoryBatchHoldRequest(
                batch_id=live.batch_id,
                reason="review",
                action=action,
                expected_revision=revision,
                lab_evidence=proof,
            )
            return await add_inventory_batch(live.item_id, req, idem=str(uuid.uuid4()), user=actor)

        async def mutate(sql, *args):
            await live.owner.execute(
                f"UPDATE inventory_lab_artifacts SET {sql} WHERE doc_id=$1", doc, *args
            )

        try:
            await live.owner.execute(
                """INSERT INTO documents(doc_id,tenant_id,category,title,storage_ref)
                   VALUES ($1,$2::uuid,'lab_result','QA','lab-report')""",
                doc,
                live.tenant,
            )
            with pytest.raises(HTTPException, match="inventory_lab_artifact_unavailable"):
                await change("record_lab", 0, report)
            await live.owner.execute(
                """INSERT INTO inventory_lab_artifacts
                   (tenant_id,doc_id,version,item_id,batch_id,storage_ref,document_bytes,assay,attested_by)
                   VALUES($1::uuid,$2,1,$3,$4,'lab-report',$5,$6::jsonb,'document-review')""",
                live.tenant,
                doc,
                live.item_id,
                live.batch_id,
                body,
                evidence.model_dump_json(),
            )
            async with router.tenant_connection(_user(live.other_tenant)) as conn:
                assert not await conn.fetchval(
                    "SELECT 1 FROM inventory_lab_artifacts WHERE doc_id=$1", doc
                )
            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                async with router.tenant_connection(actor) as conn:
                    await conn.execute(
                        "UPDATE inventory_lab_artifacts SET attested_by='self' WHERE doc_id=$1", doc
                    )
            for bad in (
                evidence,
                report.model_copy(update={"sample_id": "another"}),
                report.model_copy(update={"content_sha256": "0" * 64}),
            ):
                with pytest.raises(HTTPException, match="inventory_lab_artifact_unavailable"):
                    await change("record_lab", 0, bad)
            marked = await change("record_lab", 0, report)
            assert marked["on_hold"] and marked["lab_evidence_basis"] == "matched_document_bytes"
            with pytest.raises(asyncpg.PostgresError, match="inventory_lab_binding_required"):
                await live.owner.execute(
                    "UPDATE inventory_batches SET lab_reports='[]'::jsonb WHERE batch_id=$1",
                    live.batch_id,
                )
            await mutate("document_bytes=$2", body + b" altered")
            with pytest.raises(HTTPException, match="inventory_lab_artifact_unavailable"):
                await change("release", 1)
            await mutate("document_bytes=$2", body)
            await change("release", 1)
            assert (await list_inventory_items(user=actor))[0]["total_quantity"] == 10
            for mismatch in (
                "document_bytes='different'::bytea",
                "storage_ref='other'",
                "batch_id='other'",
                "revoked_at=statement_timestamp()",
            ):
                await mutate(mismatch)
                assert (await list_inventory_items(user=actor))[0]["total_quantity"] == 0
                (detail,) = await list_expiring_batches(days=1, user=actor, batch_id=live.batch_id)
                assert (
                    detail["lab_release_invalidated"]
                    and detail["lab_evidence_basis"] == "document_bytes_required"
                )
                with pytest.raises(HTTPException) as blocked:
                    await router.create_operation_ledger_record(
                        _request(router, live), user=actor, idem=str(uuid.uuid4())
                    )
                assert blocked.value.detail["reason"] == "inventory_lab_document_unavailable"
                await mutate(
                    "document_bytes=$2,storage_ref='lab-report',batch_id=$3,revoked_at=NULL",
                    body,
                    live.batch_id,
                )
            assert (await live.stock(), await live.operations()) == (10, 0)
            await router.create_operation_ledger_record(
                _request(router, live), user=actor, idem=str(uuid.uuid4())
            )
            assert await live.stock() == 6
            await live.owner.execute("DELETE FROM inventory_lab_artifacts WHERE doc_id=$1", doc)
            with pytest.raises(HTTPException, match="inventory_lab_artifact_unavailable"):
                await change("record_lab", 2, evidence)
            assert (await list_inventory_items(user=actor))[0]["total_quantity"] == 0
        finally:
            await live.owner.execute("DELETE FROM inventory_lab_artifacts WHERE doc_id=$1", doc)
            await live.owner.execute("DELETE FROM documents WHERE doc_id=$1", doc)

    _run(monkeypatch, case, flag=True)


def test_recall_alert_atomicity_replay_visibility_and_debit_refusal(monkeypatch):
    from fastapi import HTTPException

    async def case(live, router):
        from api.inventory_models import InventoryBatchHoldRequest
        from api.routers.alerts import list_alerts
        from api.routers.inventory import _record_recall_alert, add_inventory_batch

        owner = _user(live.tenant)
        key = str(uuid.uuid4())

        async def change(action, revision, idem, user=owner):
            body = InventoryBatchHoldRequest(
                action=action, expected_revision=revision, batch_id=live.batch_id, reason="review"
            )
            return await add_inventory_batch(live.item_id, body, idem=idem, user=user)

        async def notices(user):
            return await list_alerts(
                status="active", severity="critical", limit=10, offset=0, user=user
            )

        try:
            with pytest.raises(HTTPException) as denied:
                await change("recall", 0, key, user=_user(live.tenant, "worker"))
            assert denied.value.status_code == 403
            # Force a real alert PK violation before the hold update, after command insertion.
            collision = await _record_recall_alert(live.owner, live.tenant, live.batch_id, 1)
            with pytest.raises(asyncpg.UniqueViolationError):
                await change("recall", 0, key)
            row = await live.owner.fetchrow(
                "SELECT on_hold, hold_revision FROM inventory_batches WHERE batch_id=$1",
                live.batch_id,
            )
            assert tuple(row) == (False, 0)
            assert not await live.owner.fetchval(
                "SELECT EXISTS(SELECT 1 FROM commands WHERE command_id=$1::uuid)", key
            )
            await live.owner.execute("DELETE FROM alerts WHERE alert_id=$1", collision)
            recalled = await change("recall", 0, key)
            assert recalled["on_hold"] and recalled["recall_alert_id"] == collision
            assert recalled["recall_receipt"] == {
                "in_app_notice": "recorded",
                "external_delivery_verified": False,
                "recipient_acknowledgement": None,
                "quantity_returned": None,
            }
            assert recalled == await change("recall", 0, key)
            (notice,) = await notices(owner)
            assert notice.alert_id == collision and live.batch_id in notice.message_ar
            assert not await notices(_user(live.other_tenant))
            with pytest.raises(HTTPException) as refused:
                await change("release", 1, str(uuid.uuid4()))
            assert (
                refused.value.status_code == 409
                and refused.value.detail == "inventory_batch_recalled"
            )
            with pytest.raises(HTTPException) as held:
                await router.create_operation_ledger_record(
                    _request(router, live), user=owner, idem=str(uuid.uuid4())
                )
            assert held.value.detail["reason"] == "inventory_batch_on_hold"
            assert (await live.stock(), await live.operations()) == (10.0, 0)
        finally:
            await live.owner.execute("DELETE FROM alerts WHERE tenant_id=$1::uuid", live.tenant)

    _run(monkeypatch, case, flag=True)


@pytest.mark.parametrize(
    "change",
    [
        "before_release",
        "version",
        "replacement",
        "removed",
        "category",
        "blank",
        "legacy",
        "unbound",
    ],
)
def test_lab_release_tracks_current_document_for_stock_and_debits(monkeypatch, change):
    """A replaced or withdrawn lab report can no longer support consumption."""
    from fastapi import HTTPException

    async def case(live, router):
        from api.inventory_models import InventoryBatchHoldRequest, InventoryLabEvidence
        from api.routers.inventory import (
            add_inventory_batch,
            list_expiring_batches,
            list_inventory_items,
        )

        owner = _user(live.tenant)
        today = (await live.owner.fetchval("SELECT CURRENT_DATE")).isoformat()
        doc = str(uuid.uuid4())
        evidence = InventoryLabEvidence(
            doc_id=doc,
            version=1,
            laboratory="lab",
            sample_id="sample",
            sampled_on=today,
            reported_on=today,
            result="pass",
        )

        async def change_hold(action, revision):
            req = InventoryBatchHoldRequest(
                batch_id=live.batch_id,
                reason="review",
                action=action,
                expected_revision=revision,
                lab_evidence=evidence if action == "record_lab" else None,
            )
            return await add_inventory_batch(live.item_id, req, idem=str(uuid.uuid4()), user=owner)

        async def available():
            (item,) = await list_inventory_items(user=owner)
            return item["total_quantity"]

        try:
            await live.owner.execute(
                """INSERT INTO documents (doc_id,tenant_id,category,title,storage_ref)
                   VALUES ($1,$2::uuid,'lab_result','QA','report.original')""",
                doc,
                live.tenant,
            )
            await change_hold("record_lab", 0)
            assert await available() == 0
            if change == "before_release":
                await live.owner.execute(
                    "UPDATE documents SET storage_ref='replacement' WHERE doc_id=$1", doc
                )
                with pytest.raises(HTTPException) as refusal:
                    await change_hold("release", 1)
                assert refusal.value.detail == "inventory_lab_document_unavailable"
                return
            if change != "legacy":
                await change_hold("release", 1)
                assert await available() == 10
            if change in {"legacy", "unbound"}:
                await live.owner.execute(
                    """UPDATE inventory_batches SET lab_reports=lab_reports #- '{0,storage_digest}'
                       WHERE batch_id=$1""",
                    live.batch_id,
                )
                if change == "legacy":
                    with pytest.raises(HTTPException) as refusal:
                        await change_hold("release", 1)
                    assert refusal.value.detail == "inventory_lab_document_unavailable"
                    assert await available() == 0
                    assert (await live.stock(), await live.operations()) == (10.0, 0)
                    return
            else:
                await live.owner.execute(
                    {
                        "version": "UPDATE documents SET version=2 WHERE doc_id=$1",
                        "replacement": "UPDATE documents SET storage_ref='replacement' WHERE doc_id=$1",
                        "removed": "DELETE FROM documents WHERE doc_id=$1",
                        "category": "UPDATE documents SET category='other' WHERE doc_id=$1",
                        "blank": "UPDATE documents SET storage_ref='   ' WHERE doc_id=$1",
                    }[change],
                    doc,
                )
            assert await available() == 0
            (detail,) = await list_expiring_batches(days=1, user=owner, batch_id=live.batch_id)
            assert detail["lab_release_invalidated"] is True
            with pytest.raises(HTTPException) as blocked:
                await router.create_operation_ledger_record(
                    _request(router, live), user=owner, idem=str(uuid.uuid4())
                )
            assert blocked.value.detail["reason"] == "inventory_lab_document_unavailable"
            assert (await live.stock(), await live.operations()) == (10.0, 0)
        finally:
            await live.owner.execute("DELETE FROM documents WHERE doc_id=$1", doc)

    _run(monkeypatch, case, flag=True)


@pytest.mark.parametrize(
    ("offset", "refusal"),
    [(-7, "inventory_batch_not_received"), (0, None), (1, "inventory_batch_expired")],
)
def test_deduction_respects_operation_day_as_well_as_booking_day(monkeypatch, offset, refusal):
    """A lot valid today does not cover a different consumption date."""
    from datetime import timedelta

    from fastapi import HTTPException

    async def case(live, router):
        today = await live.owner.fetchval(
            """UPDATE inventory_batches SET received_at=CURRENT_DATE, expiry_date=CURRENT_DATE
               WHERE batch_id=$1 RETURNING CURRENT_DATE""",
            live.batch_id,
        )
        data = _request(router, live, item=live.item_id).model_dump()
        data["operation_date"] = today + timedelta(days=offset)
        req = router.OperationLedgerIn.model_validate(data)
        user = _user(live.tenant)
        key = str(uuid.uuid4())
        if refusal:
            with pytest.raises(HTTPException) as err:
                await router.create_operation_ledger_record(req, user=user, idem=key)
            assert err.value.status_code == 409 and err.value.detail["reason"] == refusal
            assert (await live.stock(), await live.operations()) == (10, 0)
        else:
            await router.create_operation_ledger_record(req, user=user, idem=key)
            await router.create_operation_ledger_record(req, user=user, idem=key)
            assert (await live.stock(), await live.operations()) == (6, 1)
        trace = await router.list_operation_ledger_records(
            user=user, date_from=None, date_to=None, inventory_batch_id=live.batch_id
        )
        assert trace["total"] == (0 if refusal else 1)

    _run(monkeypatch, case, flag=True)
