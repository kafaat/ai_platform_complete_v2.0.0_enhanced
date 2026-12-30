"""Exercise the offline, independently reviewed intake using the v153 store under RLS."""

import asyncio
import hashlib
import json
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from tests_v9.test_water_source_assignment_journey_live_pg import _run

pytestmark = pytest.mark.integration


def _journey(monkeypatch, tmp_path, scenario):
    path = tmp_path / "review.json"
    monkeypatch.setenv("SAHOOL_STRESS_APPROVALS_FILE", str(path))
    approvals = {}

    async def case(client, db, fields, actor):
        from api.crop_stress_ingestion import import_product
        from api.crop_stress_memory_service import read_snapshot
        from api.platform_runtime import get_pool

        field = fields[0]
        tenant = await db.fetchval("SELECT tenant_id FROM fields WHERE field_id=$1", field)
        seasons = (uuid4().hex, uuid4().hex)
        # A field has one active season (uq_seasons_one_active): the second one is already closed.
        for season, status in zip(seasons, ("active", "closed"), strict=True):
            await db.execute(
                "INSERT INTO seasons(tenant_id,field_id,season_id,sowing_date,status,season_end) "
                "VALUES ($1,$2,$3,current_date-8,$4::text,CASE WHEN $4::text='closed' THEN current_date END)",
                tenant,
                field,
                season,
                status,
            )
        stamp = datetime.now(UTC) - timedelta(days=1)

        def product(name, value, index=0, days=0, **changes):
            item = dict(
                tenant_id=str(tenant),
                field_id=field,
                season_id=seasons[index],
                source_service="test-reviewed",
                schema="canonical_stress_product.v1",
                product_id=name,
                product_version="test.1",
                kind="observation",
                observed_at=(stamp - timedelta(days=days)).isoformat(),
                unit="ratio",
                quality_status="final",
                stress_signals=[
                    dict(type="heat", evidence_id="obs-" + name, severity=value),
                ],
            )
            item.update(changes)
            raw = json.dumps(item).encode()
            approvals[hashlib.sha256(raw).hexdigest()] = {
                key: item[key]
                for key in (
                    "tenant_id",
                    "field_id",
                    "season_id",
                    "source_service",
                    "product_version",
                )
            } | {"approval_id": "review-" + name}
            path.write_text(json.dumps(approvals), encoding="utf-8")
            return raw

        async def submit(raw):
            async with get_pool().acquire() as conn:
                return await import_product(conn, raw)

        async def read(index=0):
            async with get_pool().acquire() as conn:
                return await read_snapshot(conn, tenant, field, seasons[index])

        async def totals():
            return tuple(
                await db.fetchrow(
                    "SELECT (SELECT count(*) FROM crop_stress_events WHERE field_id=$1), "
                    "(SELECT count(*) FROM crop_stress_memory_snapshots WHERE field_id=$1), "
                    "(SELECT count(*) FROM events e JOIN event_outbox o USING(event_id) "
                    "WHERE e.entity_id=$1 AND e.event_type='agronomy.stress.ingested')",
                    field,
                )
            )

        await scenario(product, submit, read, totals)

    _run(case)


def test_f02_late_duplicate_rebuild_scope_and_read_only(monkeypatch, tmp_path):
    async def scenario(product, submit, read, totals):
        fresh = product("same", 0)
        assert await read() is None
        zero = await submit(fresh)
        assert zero["snapshot"]["overall_burden"] == 0
        late = product("early", 0.7, days=1)
        a, b = await asyncio.gather(submit(late), submit(late))
        assert sorted(r["receipt"]["persisted"] for r in (a, b)) == [0, 1]
        assert a["snapshot"] == b["snapshot"] and a["request_id"] == b["request_id"]
        assert a["snapshot"]["as_of"] == zero["snapshot"]["as_of"]
        assert a["snapshot"]["evidence_ids"] == ["obs-early", "obs-same"]
        assert a["snapshot"]["overall_burden"] > 0
        other = await submit(product("same", 0, index=1))
        assert other["receipt"]["persisted"] == 1
        assert (await submit(fresh))["snapshot"] == a["snapshot"]
        assert await totals() == (3, 3, 3)
        for _ in range(2):
            assert await read() == a["snapshot"] and await read(1) == other["snapshot"]
        assert await totals() == (3, 3, 3)

    _journey(monkeypatch, tmp_path, scenario)


def test_f02_reject_unreviewed_incomplete_and_reused_evidence(monkeypatch, tmp_path):
    async def scenario(product, submit, read, totals):
        raw = product("review", 0.9)
        with pytest.raises(PermissionError):
            await submit(raw + b" ")
        for invalid in (
            product("partial", 0, partial=True),
            product("missing", None),
            product("provisional", 0, quality_status="preliminary"),
            product("unit", 0, unit="percent"),
            product("future", 0, days=-9),
            product("wrong", 0, season_id="not-owned"),
            product("before", 0, days=18),
        ):
            with pytest.raises(ValueError):
                await submit(invalid)
        assert await totals() == (0, 0, 0)
        await submit(raw)
        with pytest.raises(ValueError, match="reused"):
            await submit(product("review", 0.4))
        assert await totals() == (1, 1, 1)

    _journey(monkeypatch, tmp_path, scenario)
