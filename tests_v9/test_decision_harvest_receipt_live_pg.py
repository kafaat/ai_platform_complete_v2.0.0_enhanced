"""The decision service stores a weighed harvest once, against its own migrated tables."""

from __future__ import annotations

import importlib.util
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import uuid4

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.security]
SERVICE = Path(__file__).resolve().parents[1] / "services/decision-service"


class Store:
    def __init__(self, db, writer):
        self.db, self.writer, self.tenant = db, writer, str(uuid4())

    async def earlier(self, **values):
        row = {
            "field_id": "f1",
            "farm_id": "farm-1",
            "season_id": "s1",
            "crop": "wheat",
            "accepted": True,
            "actual_yield_t_ha": None,
            "predicted_yield_t_ha": 3.0,
            "matured_within_lag": True,
            "issued_at": datetime.now(UTC) - timedelta(days=9),
            **values,
        }
        marks = ",".join(f"${n}" for n in range(3, len(row) + 3))
        return await self.db.fetchval(
            f"""INSERT INTO recommendation_outcomes(tenant_id,recommendation_id,{",".join(row)})
                VALUES($1::uuid,$2,{marks}) RETURNING outcome_id""",
            self.tenant,
            "r1",
            *row.values(),
        )

    async def write(self, receipt):
        return await self.writer.persist_recommendation_outcome(
            tenant_id=self.tenant, payload=receipt
        )

    async def rows(self):
        return await self.db.fetch("SELECT * FROM recommendation_outcomes ORDER BY outcome_id")

    async def events(self):
        return await self.db.fetchval("SELECT count(*) FROM decision_outbox_events")


@pytest.fixture
async def store(monkeypatch):
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("needs disposable PostgreSQL with TEMP privilege")
    pytest.importorskip("asyncpg")
    from live_connection import rolled_back_connection

    monkeypatch.syspath_prepend(str(SERVICE))
    spec = importlib.util.spec_from_file_location(
        "decision_receipt_store", SERVICE / "persistence.py"
    )
    writer = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(writer)

    def migration(number):
        return next((SERVICE / "migrations").glob(f"{number}_*.sql")).read_text(encoding="utf-8")

    async with rolled_back_connection() as db:
        # Temporary tables: no migration of the service can touch a shared platform table.
        await db.execute("SET LOCAL search_path TO pg_temp")
        first = migration("001").split("CREATE EXTENSION IF NOT EXISTS pgcrypto;")[1]
        await db.execute(first.replace("CREATE TABLE IF NOT EXISTS", "CREATE TEMP TABLE"))
        for number in ("026", "032", "040"):
            await db.execute(migration(number))
        await db.execute("SET LOCAL search_path TO pg_temp,public")
        monkeypatch.setattr(writer, "acquire_connection", AsyncMock(return_value=db))
        built = Store(db, writer)
        await db.fetchval("SELECT set_config('app.current_tenant',$1,true)", built.tenant)
        yield built


def _receipt(*, verified=True, actual=3.2, key="a"):
    return SimpleNamespace(
        recommendation_id="r1",
        decision_id=None,
        field_id="f1",
        season_id="s1",
        outcome="actual_recorded",
        confidence=None,
        idempotency_key="harvest:" + key * 64 if verified else "manual:key",
        metadata={
            "source": "verified_harvest" if verified else "manual",
            "harvest_digest": "b" * 64,
            "actual_yield_t_ha": actual,
            "predicted_yield_t_ha": 3.0,
            "matured_within_lag": True,
            "crop": "wheat",
            "farm_id": "farm-1",
        },
    )


async def test_the_same_measurement_is_reused_and_a_different_one_is_refused(store):
    known = await store.earlier(actual_yield_t_ha=3.2)
    result = await store.write(_receipt())
    assert result["outcome_id"] == known and result["replayed"]
    with pytest.raises(ValueError, match="outcome_already_recorded"):
        await store.write(_receipt(actual=4.5, key="c"))
    assert len(await store.rows()) == 1 and await store.events() == 0


async def test_the_last_acceptance_is_kept_and_the_write_is_serialized(store):
    import asyncpg

    now = datetime.now(UTC)
    await store.earlier(accepted=True, issued_at=now)
    await store.earlier(accepted=False, issued_at=now - timedelta(days=1))
    receipt = _receipt()
    expected = store.writer._recommendation_outcome_request_hash(receipt)
    result = await store.write(receipt)
    assert not result["replayed"] and await store.events() == 1
    (row,) = [r for r in await store.rows() if r["outcome_id"] == result["outcome_id"]]
    assert row["accepted"] and json.loads(row["metadata"])["accepted"]
    assert row["request_hash"] == expected
    other = await asyncpg.connect(os.environ["TEST_DATABASE_URL"], timeout=5)
    try:
        assert not await other.fetchval(
            "SELECT pg_try_advisory_xact_lock(hashtext($1))", f"reco-outcome:{store.tenant}:r1"
        )
    finally:
        await other.close()


async def test_a_manual_observation_stays_a_separate_row(store):
    await store.earlier(actual_yield_t_ha=3.2)
    result = await store.write(_receipt(verified=False))
    assert not result["replayed"]
    assert len(await store.rows()) == 2 and await store.events() == 1


@pytest.mark.parametrize(
    "change",
    [
        {"season_id": "s2"},
        {"farm_id": "f2"},
        {"field_id": "f2"},
        {"crop": "barley"},
        {"matured_within_lag": False},
        {"predicted_yield_t_ha": 2.0},
    ],
)
async def test_an_earlier_row_of_another_scope_is_never_relabelled(store, change):
    await store.earlier(actual_yield_t_ha=3.2, **change)
    before = await store.rows()
    with pytest.raises(ValueError, match="existing_outcome"):
        await store.write(_receipt())
    assert await store.rows() == before and await store.events() == 0


async def test_one_delivery_key_carries_one_content(store):
    first = await store.write(_receipt())
    again = await store.write(_receipt())
    assert again["replayed"] and again["outcome_id"] == first["outcome_id"]
    with pytest.raises(ValueError, match="idempotency_key reused"):
        await store.write(_receipt(actual=3.3))
    assert len(await store.rows()) == 1 and await store.events() == 1


async def test_two_earlier_measurements_are_never_chosen_between(store):
    for _ in range(2):
        await store.earlier(actual_yield_t_ha=3.2, season_id=None)
    with pytest.raises(ValueError, match="ambiguous_outcome"):
        await store.write(_receipt())
    assert [r["season_id"] for r in await store.rows()] == [None, None]
    assert await store.events() == 0
