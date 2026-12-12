"""P4 parent scope must be established before a child evidence write."""

import asyncio
from unittest.mock import AsyncMock, MagicMock

import p4_store
import pytest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "table,verification_id,parents,expected_reads",
    [
        ("soil_verification_records", None, [None], 1),
        ("soil_outcome_records", None, [None], 1),
        ("soil_outcome_records", "v", [1, None], 2),
    ],
)
def test_parent_refusal_precedes_insert(table, verification_id, parents, expected_reads):
    conn = MagicMock()
    conn.execute = AsyncMock()
    conn.fetchval = AsyncMock(side_effect=parents)
    conn.fetchrow = AsyncMock()
    pool = MagicMock()
    pool.acquire.return_value.__aenter__.return_value = conn
    extra = {"execution_id": "e"}
    if table == "soil_outcome_records":
        extra["verification_id"] = verification_id
    with pytest.raises(p4_store.P4EvidenceWriteConflict):
        asyncio.run(
            p4_store.insert_p4_evidence(
                pool,
                table=table,
                id_column="outcome_id" if table == "soil_outcome_records" else "verification_id",
                record_id="child",
                tenant_id="tenant-a",
                field_id="pivot-a",
                payload={},
                extra=extra,
            )
        )
    assert conn.fetchval.await_count == expected_reads
    execution = conn.fetchval.await_args_list[0]
    assert execution.args[1:] == ("e", "tenant-a", "pivot-a")
    if expected_reads == 2:
        verification = conn.fetchval.await_args_list[1]
        assert verification.args[1:] == ("v", "tenant-a", "pivot-a", "e")
    conn.fetchrow.assert_not_awaited()
