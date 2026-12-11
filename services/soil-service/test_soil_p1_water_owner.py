"""Water evidence replay regression, using SQLite as an explicitly limited SQL surrogate.

No PostgreSQL locks, RLS or concurrent transaction guarantees are tested here.
"""

import asyncio
import re
import sqlite3
from contextlib import asynccontextmanager
from datetime import UTC, datetime
from unittest.mock import AsyncMock

import main
import p1_store
import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient
from p1_products import build_water_profile
from routers.p1_products import router

from shared.contracts.soil import IrrigationWaterSample

pytestmark = pytest.mark.unit


class SqlSurrogate:
    def __init__(self):
        self.db = sqlite3.connect(":memory:", check_same_thread=False)
        self.db.row_factory = sqlite3.Row
        self.db.executescript("""
            PRAGMA foreign_keys=ON;
            CREATE TABLE irrigation_water_samples (
              sample_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, field_id TEXT,
              source_id TEXT NOT NULL, sampled_at TEXT NOT NULL, approved INTEGER NOT NULL,
              payload TEXT NOT NULL
            );
            CREATE TABLE irrigation_water_profiles (
              water_profile_id TEXT PRIMARY KEY, tenant_id TEXT NOT NULL, field_id TEXT,
              source_id TEXT NOT NULL, sample_id TEXT NOT NULL REFERENCES irrigation_water_samples,
              payload TEXT NOT NULL, effective_at TEXT NOT NULL,
              created_at TEXT DEFAULT CURRENT_TIMESTAMP, UNIQUE(tenant_id,sample_id)
            );
        """)

    @asynccontextmanager
    async def acquire(self):
        yield self

    @asynccontextmanager
    async def transaction(self):
        with self.db:
            yield

    async def execute(self, query, *args):
        if query.startswith("SELECT set_config"):
            return
        return self._execute(query, args)

    async def fetchrow(self, query, *args):
        row = self._execute(query, args).fetchone()
        if row is None:
            return None
        row = dict(row)
        if "effective_at" in row:
            row["effective_at"] = datetime.fromisoformat(row["effective_at"])
        return row

    def _execute(self, query, args):
        query = query.replace("::jsonb", "").replace("::text", "").replace("FOR SHARE", "")
        query = query.replace("(payload - 'profile_id')", "json_remove(payload,'$.profile_id')")
        query = query.replace("($5 - 'profile_id')", "json_remove($5,'$.profile_id')")
        query = re.sub(r"\$(\d+)", r":p\1", query)
        bindings = {
            f"p{i}": value.isoformat() if isinstance(value, datetime) else value
            for i, value in enumerate(args, 1)
        }
        return self.db.execute(query, bindings)

    def rows(self, table):
        return [tuple(row) for row in self.db.execute(f"SELECT * FROM {table}")]


@pytest.fixture
def pool():
    conn = SqlSurrogate()
    yield conn
    conn.db.close()


def records(
    *,
    sample_id="synthetic-sample",
    tenant_id="tenant-a",
    field_id="pivot-a",
    source_id="well-a",
    approved=False,
    profile_id="synthetic-profile",
):
    time = datetime(2026, 11, 24, tzinfo=UTC)
    sample = IrrigationWaterSample(
        sample_id=sample_id,
        tenant_id=tenant_id,
        field_id=field_id,
        source_id=source_id,
        sampled_at=time,
        approved=approved,
        ecw_ds_m=1.5,
        na_meq_l=2,
        ca_meq_l=3,
        mg_meq_l=1,
        hco3_meq_l=2,
    )
    profile = build_water_profile(sample).model_copy(update={"profile_id": profile_id})
    return sample, profile


def save(pool, **kwargs):
    return asyncio.run(p1_store.save_water(pool, *records(**kwargs)))


def test_first_write(pool):
    assert save(pool)["profile_id"] == "synthetic-profile"
    assert len(pool.rows("irrigation_water_samples")) == 1
    assert len(pool.rows("irrigation_water_profiles")) == 1


def test_exact_replay_preserves_profile_identity(pool):
    original = save(pool)
    assert save(pool, profile_id="new-generated-id") == original
    assert pool.rows("irrigation_water_profiles")[0][0] == original["profile_id"]


@pytest.mark.parametrize(
    "changed",
    [
        {"field_id": "pivot-b"},
        {"tenant_id": "tenant-b"},
        {"source_id": "well-b"},
        {"approved": True},
    ],
)
def test_reused_sample_id_cannot_change_evidence(pool, changed):
    save(pool)
    before = [
        pool.rows(table) for table in ("irrigation_water_samples", "irrigation_water_profiles")
    ]
    with pytest.raises(ValueError, match="water sample identity unavailable"):
        save(pool, profile_id="new-generated-id", **changed)
    assert before == [
        pool.rows(table) for table in ("irrigation_water_samples", "irrigation_water_profiles")
    ]


def test_inconsistent_historical_profile_is_not_rewritten(pool):
    save(pool)
    pool.db.execute(
        "UPDATE irrigation_water_profiles SET payload=json_set(payload,'$.profile_id','wrong')"
    )
    pool.db.commit()
    before = pool.rows("irrigation_water_profiles")
    with pytest.raises(ValueError, match="water profile differs from stored evidence"):
        save(pool, profile_id="new-generated-id")
    assert pool.rows("irrigation_water_profiles") == before


def test_mismatched_projection_rolls_back_sample(pool):
    sample, profile = records()
    profile.field_id = "pivot-b"
    with pytest.raises(ValueError, match="water profile does not reference its sample"):
        asyncio.run(p1_store.save_water(pool, sample, profile))
    assert pool.rows("irrigation_water_samples") == []
    assert pool.rows("irrigation_water_profiles") == []


def test_new_sample_is_a_separate_evidence_record(pool):
    save(pool)
    save(pool, sample_id="new-sample", profile_id="new-profile", approved=True)
    assert len(pool.rows("irrigation_water_samples")) == 2
    assert len(pool.rows("irrigation_water_profiles")) == 2


def read(pool, tenant="tenant-a", source="well-a"):
    return asyncio.run(
        p1_store.get_latest(pool, tenant, "irrigation_water_profiles", "source_id", source)
    )


def test_read_replays_original_water_engine(pool):
    original = save(pool)
    assert read(pool) == original
    assert read(pool, tenant="tenant-b") is None
    assert read(pool, source="well-b") is None


@pytest.mark.parametrize(
    "corruption",
    [
        "UPDATE irrigation_water_profiles SET payload=json_set(payload,'$.sar',99)",
        "UPDATE irrigation_water_profiles SET payload=json_set(payload,'$.approval_status','approved')",
        "UPDATE irrigation_water_profiles SET field_id='pivot-b'",
        "UPDATE irrigation_water_samples SET tenant_id='tenant-b'",
        "UPDATE irrigation_water_samples SET approved=1",
        "UPDATE irrigation_water_samples SET payload=json_set(payload,'$.source_id','well-b')",
    ],
)
def test_read_blocks_inconsistent_historical_owner_evidence(pool, corruption):
    save(pool)
    pool.db.execute(corruption)
    pool.db.commit()
    with pytest.raises(ValueError, match="water (sample|profile)"):
        read(pool)


@pytest.fixture
def api(pool, monkeypatch):
    monkeypatch.setattr(main, "_pool", pool)
    monkeypatch.setattr(main, "_require_service_token", lambda token: None)
    owner = AsyncMock(return_value="tenant-a")
    monkeypatch.setattr(main, "_require_field_tenant", owner)
    app = FastAPI()
    app.include_router(router)

    @app.middleware("http")
    async def tenant_context(request, call_next):
        token = main._REQ_TENANT.set("tenant-a")
        try:
            return await call_next(request)
        finally:
            main._REQ_TENANT.reset(token)

    with TestClient(app) as client:
        yield client, owner


def test_api_replay_and_conflicting_approval(api):
    client, _ = api
    sample, _ = records()
    payload = sample.model_dump(mode="json")
    url = "/v1/soil/irrigation-water/samples"
    first = client.post(url, json=payload)
    assert first.status_code == 201
    assert client.post(url, json=payload).json() == first.json()
    assert client.post(url, json={**payload, "approved": True}).status_code == 409
    assert client.get("/v1/soil/irrigation-water/sources/well-a/profile").json() == first.json()


def test_api_unknown_field_owner_is_refused(api, pool):
    client, owner = api
    owner.return_value = None
    sample, _ = records()
    result = client.post("/v1/soil/irrigation-water/samples", json=sample.model_dump(mode="json"))
    assert result.status_code == 403
    assert pool.rows("irrigation_water_samples") == []


def test_api_inconsistent_historical_profile_is_unavailable(api, pool):
    client, _ = api
    save(pool)
    pool.db.execute("UPDATE irrigation_water_profiles SET payload=json_set(payload,'$.sar',99)")
    pool.db.commit()
    assert client.get("/v1/soil/irrigation-water/sources/well-a/profile").status_code == 503
