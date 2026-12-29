"""Checks for the bounded query paths and savepoint handling found in the read audit."""

from __future__ import annotations

import asyncio
import importlib.util
import os
import sys
from pathlib import Path
from types import ModuleType

import pytest

from scripts.ci.backfill_ui_sync_gate import scoped_backfill_lookup
from shared.dependency_readiness import database_ready

ROOT = Path(__file__).resolve().parents[1]


def _load(monkeypatch, path, dependency, attr):
    stub = ModuleType(dependency)
    setattr(stub, attr, None)
    monkeypatch.setitem(sys.modules, dependency, stub)
    spec = importlib.util.spec_from_file_location("review_module", ROOT / path)
    module = importlib.util.module_from_spec(spec)
    monkeypatch.setitem(sys.modules, spec.name, module)
    spec.loader.exec_module(module)
    return module


@pytest.mark.unit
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


@pytest.mark.unit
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


@pytest.mark.unit
def test_status_gate_requires_the_scoped_call_in_its_own_handler():
    path = ROOT / "services/sahool-platform/api/routers/fields.py"
    src = path.read_text(encoding="utf-8")
    assert scoped_backfill_lookup(src)
    a = src.index("async def field_imagery_backfill_status_proxy(")
    b = src.index("return await get_imagery_backfill_status(", a)
    for old, new in (
        ("str(user.tenant_id)", "user.id"),
        ("await conn.fetchval", "conn.fetchval"),
        ("AND tenant_id = $2::uuid", ""),
    ):
        assert not scoped_backfill_lookup(src[:a] + src[a:b].replace(old, new) + src[b:])


@pytest.mark.unit
@pytest.mark.asyncio
async def test_soil_read_rejects_unbound_identifiers_before_connecting(monkeypatch):
    store = _load(
        monkeypatch, "services/soil-service/p4_store.py", "p4_measurements", "load_measurements"
    )
    for table in {**store._EVIDENCE, **store._PRODUCTS}:
        with pytest.raises(ValueError, match="unsupported_soil_read"):
            await store.get(None, table=table, id_column="unrelated", tenant_id="t", record_id="id")
    with pytest.raises(ValueError, match="unsupported_soil_field_read"):
        await store.list_field(
            None, table="soil_runtime_certification_runs", tenant_id="t", field_id="f"
        )


@pytest.mark.integration
@pytest.mark.asyncio
async def test_soil_read_contract_binds_tenant_and_requires_id_match(monkeypatch):
    """Deliberately omit RLS on private temp tables so it cannot hide a missing predicate."""
    if not os.getenv("TEST_DATABASE_URL"):
        pytest.skip("needs a disposable PostgreSQL session")
    asyncpg = pytest.importorskip("asyncpg")
    from live_connection import LiveConnection

    store = _load(
        monkeypatch, "services/soil-service/p4_store.py", "p4_measurements", "load_measurements"
    )
    db = await asyncpg.connect(os.environ["TEST_DATABASE_URL"])
    try:
        pool = LiveConnection(db)
        tables = {
            **store._EVIDENCE,
            **store._PRODUCTS,
            "soil_learning_attributions": ("learning_id", set()),
        }
        async with db.transaction():
            await db.execute("SET LOCAL search_path=pg_temp,pg_catalog")
            for table, (col, _) in tables.items():
                await db.execute(
                    f"CREATE TEMP TABLE {table} ({col} text, field_id text, tenant_id text, "
                    "payload jsonb, created_at timestamptz DEFAULT now()) ON COMMIT DROP"
                )
                # Require the service to set its own tenant before reading each row.
                await db.execute(
                    f"INSERT INTO {table} ({col},field_id,tenant_id,payload) "
                    "VALUES ('id','f','t',$1::jsonb),('other','f','u',$2::jsonb)",
                    '{"ok": true}',
                    '{"ok": false}',
                )
                if table != "soil_learning_attributions":
                    values = dict(table=table, id_column=col, tenant_id="t")
                    assert await store.get(pool, record_id="id", **values) == {"ok": True}
                    assert await db.fetchval("SELECT current_setting('app.current_tenant')") == "t"
                    assert await store.get(pool, record_id="other", **values) is None
                if table in store._EVIDENCE or table == "soil_learning_attributions":
                    rows = await store.list_field(pool, table=table, tenant_id="t", field_id="f")
                    assert rows == [{"ok": True}]
                    assert not await store.list_field(
                        pool, table=table, tenant_id="t", field_id="other"
                    )
    finally:
        await db.close()


def _confidence():
    import api.main  # noqa: F401
    from api.routers import decision_confidence

    return decision_confidence


@pytest.mark.unit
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


@pytest.mark.integration
@pytest.mark.asyncio
async def test_confidence_reads_only_the_authoritative_field_without_stalling_other_sources(
    monkeypatch,
):
    from datetime import UTC, datetime
    from types import SimpleNamespace
    from unittest.mock import AsyncMock
    from uuid import uuid4

    from fastapi import HTTPException
    from test_field_measurement_events_live_pg import scenario

    dc = _confidence()
    async with scenario(monkeypatch) as (_client, db, actor, field, _season):
        from api import decision_sor_mode
        from api.routers import evidence_map

        monkeypatch.setenv("FEATURE_DECISION_CONFIDENCE", "true")
        mode = SimpleNamespace(strict_decision_service_required=False)
        monkeypatch.setattr(decision_sor_mode, "get_platform_decision_sor_mode", lambda: mode)
        point = {"datetime": datetime.now(UTC).date().isoformat()}
        monkeypatch.setattr(dc, "latest_index_points", AsyncMock(return_value=[point]))
        # Keep the old source deliberately populated after cutover to expose a silent fallback.
        await db.execute(
            "CREATE TEMP TABLE decision_record(tenant_id uuid,field_id text) ON COMMIT DROP"
        )
        await db.execute(
            "CREATE TEMP TABLE outcome_record(tenant_id uuid,field_id text,metrics jsonb) ON COMMIT DROP"
        )
        await db.execute(
            "INSERT INTO decision_record VALUES ($1::uuid,$2), ($3::uuid,$2)",
            actor.tenant_id,
            field,
            uuid4(),
        )
        await db.execute(
            """INSERT INTO outcome_record VALUES ($1::uuid,$2,'{"n_evaluated":0}'),
               ($1::uuid,'another','{"n_evaluated":1}'), ($3::uuid,$2,'{"n_evaluated":1}')""",
            actor.tenant_id,
            field,
            uuid4(),
        )
        request = AsyncMock()
        monkeypatch.setattr(evidence_map, "decision_post_json", request)

        async def score():
            view = await dc.decision_confidence_endpoint(field, actor)
            values = {item["source"]: item for item in view["components"]}
            assert values["satellite"]["value"] == 1
            return values["evidence"]["value"]

        assert await score() == 0.3
        request.assert_not_awaited()
        mode.strict_decision_service_required = True
        request.return_value = {
            "authoritative": True,
            "tenant_id": str(actor.tenant_id),
            "counts": {field: {"decisions": 1, "outcomes": 1, "successes": 1}},
        }
        assert await score() == 0.6
        request.assert_awaited_once_with(
            "/v1/evidence/field-counts",
            {"field_ids": [field]},
            tenant_id=str(actor.tenant_id),
            timeout_s=3.0,
        )
        request.return_value["tenant_id"] = str(uuid4())
        assert await score() is None
        request.side_effect = HTTPException(503, "owner unavailable")
        assert await score() is None
        request.side_effect = HTTPException(403, "permission denied")
        with pytest.raises(HTTPException) as denied:
            await score()
        assert denied.value.status_code == 403
