"""Revalidation is read-only and refuses a superseded owner label."""

from contextlib import nullcontext
from unittest.mock import AsyncMock, MagicMock

import p4_store
import pytest
from p5_certification import build_learning_manifest
from p5_history import DatasetUnavailable, load_training_dataset


@pytest.mark.unit
@pytest.mark.asyncio
async def test_history_replays_rows_and_rejects_stale_labels(monkeypatch):
    rows = {
        str(i): dict(
            learning_id=str(i),
            tenant_id="t",
            execution_id=str(i),
            outcome_id=str(i),
            source_profile_hash="h",
            field_id=str(i % 5),
            eligible_for_training=True,
        )
        for i in range(30)
    }
    manifest = build_learning_manifest(
        tenant_id="t",
        name="n",
        version="1",
        learning_rows=list(rows.values()),
        feature_schema_version="1",
        target_schema_version="1",
    )
    pool, conn = MagicMock(), MagicMock()
    pool.acquire.return_value = nullcontext(conn)
    conn.transaction.return_value = nullcontext()
    conn.execute = AsyncMock()
    conn.fetchrow = AsyncMock(
        return_value=dict(
            name="n",
            version="1",
            eligible_for_training=True,
            payload=manifest.model_dump(mode="json"),
        )
    )

    async def read(pool, *, tenant_id, learning_id):
        return rows[learning_id]

    monkeypatch.setattr(p4_store, "get_learning_attribution", read)
    args = dict(
        tenant_id="t", dataset_id=manifest.dataset_id, field_owner=AsyncMock(return_value="t")
    )
    assert len((await load_training_dataset(pool, **args))[1]) == 30
    rows["1"]["eligible_for_training"] = False
    with pytest.raises(DatasetUnavailable):
        await load_training_dataset(pool, **args)
    conn.transaction.assert_called_with(isolation="repeatable_read", readonly=True)
