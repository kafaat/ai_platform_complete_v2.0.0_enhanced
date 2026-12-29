"""H02 cutback rehearsal, using the migrated isolated DS. Does not change database grants."""

import asyncio
import os
from uuid import uuid4

import pytest
import test_wx10_10_dispatch_authorization as fixtures


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="isolated decision database required")
def test_freeze_rejects_work_and_exposes_reconciliation_debt(monkeypatch):
    import main
    import rollback
    from fastapi import HTTPException

    async def rehearse():
        tenant = str(uuid4())
        monkeypatch.setattr(fixtures, "TENANT", tenant)
        monkeypatch.setenv("DECISION_SERVICE_SOR_ENABLED", "true")
        conn = await fixtures._connect()
        try:
            initial = await rollback.inspect_tenant(conn, tenant)
            assert initial["settled"] and not initial["authorizes_cutover"]
            delivery = await fixtures._queue_live(uuid4().hex, ["11", "12", "13"])
            snapshot = await rollback.inspect_tenant(conn, tenant)
            assert snapshot["counts"]["queued"] == 1 and not snapshot["settled"]
            assert snapshot["counts"]["oldest_pending_seconds"] >= 0
            assert (await rollback.inspect_tenant(conn, str(uuid4()))) == initial
            monkeypatch.setenv("DECISION_SERVICE_SOR_ENABLED", "false")
            with pytest.raises(HTTPException) as rejected:
                await main.claim_execution_delivery(
                    delivery["execution_request_id"],
                    main.ExecutionDeliveryClaimIn(**delivery),
                    tenant,
                )
            assert rejected.value.status_code == 503
            after = await rollback.inspect_tenant(conn, tenant)
            assert not after["authorizes_cutover"] and after["counts"]["queued"] == 1
            assert after["counts"]["pending_events"] == snapshot["counts"]["pending_events"]
            async with conn.transaction(readonly=True):
                await conn.execute("SELECT set_config('app.current_tenant',$1,true)", tenant)
                assert (
                    await conn.fetchval(
                        "SELECT count(*) FROM decision_execution_delivery_attempts WHERE tenant_id=$1",
                        tenant,
                    )
                    == 0
                )
        finally:
            await conn.close()

    asyncio.run(rehearse())


def test_no_cutback_from_missing_database_or_unapproved_live(monkeypatch):
    import rollback

    monkeypatch.delenv("DATABASE_URL", raising=False)
    monkeypatch.delenv("DECISION_SERVICE_ROLLBACK_APPROVED", raising=False)
    assert rollback.main(["--inspect-tenant", str(uuid4())]) == 1
    assert rollback.main(["--live"]) == 1
    with pytest.raises(SystemExit):
        rollback.build_parser().parse_args(["--inspect-tenant", str(uuid4()), "--live"])
    assert all(not step.destructive for step in rollback._plan())


@pytest.mark.skipif(not os.getenv("DATABASE_URL"), reason="isolated decision database required")
def test_cli_releases_snapshot_pool_on_success_and_failure():
    import persistence
    import rollback

    async def verify():
        loop_key = id(asyncio.get_running_loop())
        snapshot = await rollback._inspect(str(uuid4()))
        assert snapshot["settled"] and snapshot["authorizes_cutover"] is False
        assert loop_key not in persistence._POOLS
        with pytest.raises(ValueError):
            await rollback._inspect("not-a-tenant")
        assert loop_key not in persistence._POOLS

    asyncio.run(verify())
