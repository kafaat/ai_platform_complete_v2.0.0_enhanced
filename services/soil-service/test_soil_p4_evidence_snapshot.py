"""P4 evidence writes must not overwrite previously accepted records."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import main
import pytest
from fastapi import HTTPException
from routers.p4_workflow import create_execution, create_outcome, create_verification

from shared.contracts.soil.p4 import SoilExecutionRecord, SoilOutcomeRecord, SoilVerificationRecord

pytestmark = pytest.mark.unit


@pytest.mark.parametrize("kind", ["execution", "verification", "outcome"])
@pytest.mark.parametrize("conflict", [False, True])
def test_p4_owner_write_is_immutable(monkeypatch, kind, conflict):
    scope = {"tenant_id": "tenant-a", "field_id": "pivot-a"}
    record = {
        "execution": SoilExecutionRecord(
            **scope,
            decision_id="d",
            action_type="gypsum_rate",
            profile_hash="h",
            approved_by=["synthetic-reviewer"],
        ),
        "verification": SoilVerificationRecord(**scope, execution_id="e", after={"ec": 4.0}),
        "outcome": SoilOutcomeRecord(**scope, execution_id="e", effectiveness_score=0.6),
    }[kind]
    route = {
        "execution": create_execution,
        "verification": create_verification,
        "outcome": create_outcome,
    }[kind]
    payload = record.model_dump(mode="json")
    connection = MagicMock()
    connection.execute = AsyncMock()
    connection.fetchval = AsyncMock(return_value=1)
    connection.fetchrow = AsyncMock(side_effect=[None, None if conflict else {"payload": payload}])
    connection.transaction.return_value.__aenter__ = AsyncMock()
    pool = MagicMock()
    pool.acquire.return_value.__aenter__ = AsyncMock(return_value=connection)
    monkeypatch.setattr(main, "_pool", pool)
    monkeypatch.setattr(main, "AGENT_TOKEN", "synthetic-token")
    monkeypatch.setattr(main, "_require_field_tenant", AsyncMock(return_value="tenant-a"))
    token = main._REQ_TENANT.set("tenant-a")
    try:
        command = route("pivot-a", record, "synthetic-token")
        if conflict:
            with pytest.raises(HTTPException) as exc:
                asyncio.run(command)
            assert exc.value.status_code == 409
        else:
            assert asyncio.run(command) == payload
        insert, read = connection.fetchrow.await_args_list
        assert "ON CONFLICT DO NOTHING" in insert.args[0]
        assert "UPDATE" not in insert.args[0]
        assert "tenant_id IS NOT DISTINCT FROM" in read.args[0]
        assert "field_id IS NOT DISTINCT FROM" in read.args[0]
        assert "payload=" in read.args[0]
        assert insert.args[1:] == read.args[1:]
    finally:
        main._REQ_TENANT.reset(token)
