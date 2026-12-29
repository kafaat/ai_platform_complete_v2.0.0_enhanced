"""Checks for the bounded query paths and savepoint handling found in the read audit."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import ModuleType

import pytest

from scripts.ci.backfill_ui_sync_gate import scoped_backfill_lookup
from shared.dependency_readiness import database_ready

ROOT = Path(__file__).resolve().parents[1]
pytestmark = pytest.mark.unit


def _load(monkeypatch, path, dependency, attr):
    stub = ModuleType(dependency)
    setattr(stub, attr, None)
    monkeypatch.setitem(sys.modules, dependency, stub)
    spec = importlib.util.spec_from_file_location("review_module", ROOT / path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


def test_probe_rejects_unexpected_identifiers_before_connecting(monkeypatch):
    calls = []
    monkeypatch.setattr(pytest.importorskip("asyncpg"), "connect", lambda *a, **kw: calls.append(1))
    for table, columns in (
        ("invalid", "field_id"),
        ("fields", "unknown AS field_id"),
        ("fields", "a,,b"),
    ):
        assert not asyncio.run(database_ready("fixture", table=table, columns=columns))
    assert not calls


def test_activation_adapters_cannot_cross_wire_gate_history(monkeypatch):
    m = _load(
        monkeypatch,
        "services/decision-service/activation_gate_core.py",
        "persistence",
        "database_url",
    )
    for name in ("irr_f01_reservation", "satellite_cdse"):
        table = name + "_activation"
        args = (frozenset(), frozenset(), "role", "namespace")
        assert m.GateConfig(name, table, table + "_events", *args).gate_name == name
        for history in (table, "other_events", "archive.events"):
            with pytest.raises(ValueError):
                m.GateConfig(name, table, history, *args)


def test_status_gate_requires_the_scoped_call_in_its_own_handler():
    path = ROOT / "services/sahool-platform/api/routers/fields.py"
    src = path.read_text()
    assert scoped_backfill_lookup(src)
    a = src.index("async def field_imagery_backfill_status_proxy(")
    b = src.index("return await get_imagery_backfill_status(", a)
    for old, new in (
        ("str(user.tenant_id)", "user.id"),
        ("await conn.fetchval", "conn.fetchval"),
        ("AND tenant_id = $2::uuid", ""),
    ):
        assert not scoped_backfill_lookup(src[:a] + src[a:b].replace(old, new) + src[b:])


@pytest.mark.asyncio
async def test_soil_read_contract_binds_tenant_and_requires_id_match(monkeypatch):
    store = _load(
        monkeypatch, "services/soil-service/p4_store.py", "p4_measurements", "load_measurements"
    )

    class Fake:
        @asynccontextmanager
        async def acquire(self):
            yield self

        transaction = acquire

        async def execute(self, sql, tenant):
            assert "current_tenant" in sql and tenant == "t"

        async def fetchrow(self, sql, *params):
            assert "tenant_id::text=$2" in sql and params == ("id", "t")
            return {"payload": {"ok": True}}

        async def fetch(self, sql, *params):
            assert "tenant_id::text=$2" in sql and params == ("f", "t", 100)
            return []

    for table, (col, _) in {**store._EVIDENCE, **store._PRODUCTS}.items():
        assert await store.get(
            Fake(), table=table, id_column=col, tenant_id="t", record_id="id"
        ) == {"ok": True}
        with pytest.raises(ValueError):
            await store.get(None, table=table, id_column="unrelated", tenant_id="t", record_id="id")
    for table in (*store._EVIDENCE, "soil_learning_attributions"):
        assert await store.list_field(Fake(), table=table, tenant_id="t", field_id="f") == []
    with pytest.raises(ValueError):
        await store.list_field(
            None, table="soil_runtime_certification_runs", tenant_id="t", field_id="f"
        )


def _confidence():
    import api.main  # noqa: F401
    from api.routers import decision_confidence

    return decision_confidence


@pytest.mark.asyncio
async def test_decision_confidence_refuses_free_identifiers_and_keeps_zero_distinct():
    dc = _confidence()
    for table, predicate in (
        ("unknown", None),
        ("outcome_record", None),
        ("decision_record", "extra"),
    ):
        with pytest.raises(ValueError):
            await dc._scalar(None, table, "f", predicate=predicate)
    assert dc._evidence_value(0, 0) != dc._evidence_value(None, 0)
    assert dc._evidence_value(0, 0) != dc._evidence_value(0, None)
    assert dc._evidence_value(1, None)[0] == 0.3
    assert dc._evidence_value(None, 1)[0] == 0.6


@pytest.mark.integration
@pytest.mark.asyncio
async def test_optional_schema_absence_does_not_abort_tenant_transaction():
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("migrated isolated test DB required")
    asyncpg = pytest.importorskip("asyncpg")
    dc = _confidence()
    db = await asyncpg.connect(os.environ["TEST_DATABASE_URL"])
    try:
        async with db.transaction(readonly=True):
            await db.execute("SET LOCAL search_path=pg_catalog")
            assert await dc._scalar(db, "decision_record", "f") is None
            assert (
                await dc._scalar(
                    db, "outcome_record", "f", predicate=dc.EVALUATED_OUTCOME_PREDICATE
                )
                is None
            )
            assert await db.fetchval("SELECT 1") == 1

            async def denied(*args):
                raise asyncpg.InsufficientPrivilegeError()

            with pytest.raises(asyncpg.InsufficientPrivilegeError):
                await dc._optional_read(db, denied, "fixture", "f")
            assert await db.fetchval("SELECT 2") == 2
    finally:
        await db.close()
