"""Use the migrated ledger and its restricted role to exercise opt-in inventory reads."""

from __future__ import annotations

import uuid
from datetime import date

import pytest

from tests_v9 import test_farm_ledger_inventory_deduction_live_pg as ledger

pytestmark = pytest.mark.integration


@pytest.mark.skipif(bool(ledger._WHY), reason=f"declared skip (not a pass): {ledger._WHY}")
def test_inventory_owner_evidence_is_scoped_and_receipt_bound(monkeypatch):
    from fastapi import HTTPException, Response

    async def case(live, router):
        from api.inventory_models import InventoryItemRequest
        from api.routers import agro_intelligence, inventory
        from core import input_review
        from core.authorization import Permission

        owner = ledger._user(live.tenant)
        manager = ledger._user(live.tenant, "manager")
        foreign = ledger._user(live.other_tenant)
        read = inventory.list_inventory_items
        supplier, product = uuid.uuid4(), uuid.uuid4()
        fields = [str(uuid.uuid4()) for _ in range(3)]
        rec = str(uuid.uuid4())
        o = live.owner
        tenant = live.tenant
        try:
            await o.execute(
                "INSERT INTO market_suppliers(supplier_id,tenant_id,name) VALUES($1,$2,'supplier')",
                supplier,
                tenant,
            )
            await o.execute(
                """INSERT INTO market_products(product_id,tenant_id,sku,product_name,
                       product_name_ar,category,unit_price_usd)
                   VALUES($1,$2,'A1','Example','تجريبي','fertilizer',1)""",
                product,
                tenant,
            )
            req = InventoryItemRequest(
                category="fertilizer", name="Example", market_product_id=product
            )
            for actor, item, status in (
                (manager, req, 403),
                (foreign, req, 422),
                (owner, req.model_copy(update={"name": "other"}), 422),
                (owner, req.model_copy(update={"category": "seed"}), 422),
            ):
                with pytest.raises(HTTPException) as exc:
                    await inventory.create_inventory_item(item, user=actor, idem=str(uuid.uuid4()))
                assert exc.value.status_code == status
            key = str(uuid.uuid4())
            result = await inventory.create_inventory_item(req, user=owner, idem=key)
            assert result == await inventory.create_inventory_item(req, user=owner, idem=key)
            with pytest.raises(HTTPException) as exc:
                await inventory.create_inventory_item(
                    req.model_copy(update={"name": "تجريبي"}), user=owner, idem=str(uuid.uuid4())
                )
            assert exc.value.status_code == 409
            assert (
                await o.fetchval(
                    "SELECT count(*) FROM inventory_items WHERE tenant_id=$1 AND item_id=$2",
                    tenant,
                    "inv_market_" + product.hex,
                )
                == 1
            )
            response = Response()
            match = await read(user=owner, review="identity", subject_id="A1", response=response)
            assert match["product_id"] == str(product)
            assert response.headers["Cache-Control"] == "private, no-store"
            real_has_permission = inventory.has_permission
            for denied, review, subject in [
                (Permission.INVENTORY_MANAGE, "identity", "A1"),
                (Permission.ACTIVITY_VIEW, "distribution", live.batch_id),
            ]:
                with monkeypatch.context() as scoped:
                    scoped.setattr(
                        inventory,
                        "has_permission",
                        lambda user, permission, denied=denied: (
                            permission != denied and real_has_permission(user, permission)
                        ),
                    )
                    with pytest.raises(HTTPException) as forbidden:
                        await read(user=owner, review=review, subject_id=subject)
                    assert (forbidden.value.status_code, forbidden.value.detail) == (
                        403,
                        "inventory_review_forbidden",
                    )
            await o.execute("UPDATE market_products SET active=false WHERE product_id=$1", product)
            assert await read(user=owner, review="identity", subject_id="A1") == {
                "status": "inactive"
            }
            await o.execute("UPDATE market_products SET active=true WHERE product_id=$1", product)
            for alias in ["a1", " Example ", "تجريبي", str(product)]:
                match = await read(user=owner, review="identity", subject_id=alias)
                assert match["product_id"] == str(product)
            assert await read(user=foreign, review="identity", subject_id="A1") == {
                "status": "unknown"
            }
            await o.execute(
                """INSERT INTO market_products(tenant_id,sku,product_name,category,unit_price_usd)
                   VALUES($1,'B','A1','fertilizer',1)""",
                tenant,
            )
            assert await read(user=owner, review="identity", subject_id="A1") == {
                "status": "ambiguous"
            }
            for role, review, value, status in [
                (manager, "identity", "A1", 403),
                (owner, "supplier_quality", "bad", 422),
                (owner, None, "stray", 422),
                (foreign, "supplier_quality", str(supplier), 404),
                (foreign, "distribution", live.batch_id, 404),
            ]:
                with pytest.raises(HTTPException) as exc:
                    await read(user=role, review=review, subject_id=value)
                assert exc.value.status_code == status
            report = await read(user=owner, review="supplier_quality", subject_id=str(supplier))
            assert report["lots"] == 0 and report["rejection_rate"] is None
            await o.execute(
                """UPDATE inventory_batches SET supplier_id=$1,supplier='supplier',
                    supplier_approval='{"revision":1}',lab_reports='[
                        {"evidence":{"result":"pass"}},{"evidence":{"result":"fail"}}]'
                   WHERE batch_id=$2""",
                supplier,
                live.batch_id,
            )
            report = await read(user=owner, review="supplier_quality", subject_id=str(supplier))
            assert report["conclusive_lots"] == report["failed"] == 1
            assert report["rejection_rate"] == 1 and report["small_sample"]
            assert report["supplier_return_rate"] is None and report["recalled"] == 0
            await o.execute(
                "UPDATE inventory_batches SET lab_reports='[]' WHERE batch_id=$1", live.batch_id
            )
            for index, field in enumerate(fields):
                await o.execute(
                    """INSERT INTO fields(field_id,tenant_id,farm_id,name,region)
                       VALUES ($1,$2,$3,$1,'test district')""",
                    field,
                    tenant,
                    live.farm_id,
                )
                req = ledger._request(router, live, quantity=1, item=live.item_id)
                req = req.model_copy(update={"field_id": field})
                await router.create_operation_ledger_record(req, user=owner, idem=str(uuid.uuid4()))
                dist = await read(user=owner, review="distribution", subject_id=live.batch_id)
                assert dist["external_delivery_verified"] is False
                assert dist["suppressed"] == (index < 2)
                assert all(fid not in str(dist) for fid in fields)
                if index < 2:
                    assert dist["cells"] == []
            (cell,) = dist["cells"]
            assert cell["month"] == date.today().isoformat()[:7]
            assert cell["region"] == "test district"
            assert cell["fields"] == cell["operations"] == 3 and float(cell["quantity"]) == 3
            assert dist["incomplete"]  # the fixture has no season

            async def truncated_page(conn, **scope):
                assert scope["tenant_id"] == tenant
                assert scope["inventory_batch_id"] == live.batch_id
                return {"source": "retained_receipts", "truncated": True, "entries": []}

            with monkeypatch.context() as scoped:
                scoped.setattr(input_review, "fetch_operation_records", truncated_page)
                partial = await read(user=owner, review="distribution", subject_id=live.batch_id)
                assert partial["truncated"] and partial["incomplete"]
                assert partial["cells"] == [] and not partial["external_delivery_verified"]
            # Recommendations are append-only. Seed in a savepoint on the real
            # scoped connection, read there, and roll back without a DELETE.
            async with agro_intelligence.tenant_connection(owner) as conn:
                savepoint = conn.transaction()
                await savepoint.start()
                try:
                    await conn.execute(
                        """INSERT INTO recommendations(rec_id,tenant_id,field_id,crop,delivered,recommendation)
                           VALUES($1,$2,$3,'wheat',true,'{"product_id":"p"}')""",
                        rec,
                        tenant,
                        fields[0],
                    )
                    stored = await agro_intelligence._read_stored_recommendation(conn, owner, rec)
                    assert stored["field_region"] == "test district"
                    assert (
                        await agro_intelligence._read_stored_recommendation(conn, foreign, rec)
                        is None
                    )
                finally:
                    await savepoint.rollback()
            assert await agro_intelligence._stored_recommendation(owner, rec) is None
            monkeypatch.setenv("FEATURE_FARM_OPERATIONS_LEDGER", "false")
            with pytest.raises(HTTPException) as exc:
                await read(user=owner, review="distribution", subject_id=live.batch_id)
            assert exc.value.status_code == 404
        finally:
            await o.execute("DELETE FROM farm_operation_ledger WHERE tenant_id=$1", tenant)
            await o.execute("DELETE FROM fields WHERE tenant_id=$1", tenant)
            await o.execute("DELETE FROM inventory_batches WHERE tenant_id=$1", tenant)
            await o.execute("DELETE FROM inventory_items WHERE tenant_id=$1", tenant)
            await o.execute("DELETE FROM market_products WHERE tenant_id=$1", tenant)
            await o.execute("DELETE FROM market_suppliers WHERE tenant_id=$1", tenant)

    ledger._run(monkeypatch, case, flag=True)
