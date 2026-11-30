"""PERF-04 — the task list pages, filters and counts on the server.

The client fetched every task and filtered locally. Paging alone would then hide rows and
make page counts look like totals, so the status/type filters and ``status_counts`` are
computed in SQL. The SQL built by ``task_list_filters`` runs here on a real PostgreSQL.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from pathlib import Path

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform"))

ORDER = "ORDER BY priority ASC, recommended_date ASC NULLS LAST, created_at DESC, task_id ASC"
DSN = (os.getenv("TEST_DATABASE_ADMIN_URL") or os.getenv("TEST_DATABASE_URL") or "").strip()


@pytest.mark.unit
def test_filters_are_bound_parameters_and_counts_ignore_the_status_filter():
    import api.main  # noqa: F401 - routers are imported through the app, never before it
    from api.routers.tasks import task_list_filters

    assert task_list_filters(None, None, None) == ("", [], "", [])
    scope_where, scope_args, where, args = task_list_filters("f1", "irrigation", "pending")
    assert scope_where == "WHERE field_id = $1 AND task_type = $2 "
    assert scope_args == ["f1", "irrigation"]
    assert where == "WHERE field_id = $1 AND task_type = $2 AND status = $3 "
    assert args == ["f1", "irrigation", "pending"]
    hostile = "x' OR 1=1 --"
    _, _, where, args = task_list_filters(hostile, None, None)
    assert hostile not in where and args == [hostile]


@pytest.mark.unit
def test_the_route_uses_the_ordering_this_test_pages_with_and_reports_status_counts():
    source = (
        Path(__file__).resolve().parents[1] / "services/sahool-platform/api/routers/tasks.py"
    ).read_text(encoding="utf-8")
    assert ORDER in source
    assert "status_counts=status_counts" in source
    assert "GROUP BY status" in source


@pytest.mark.integration
def test_pages_cover_1001_tasks_once_and_filters_reach_rows_beyond_the_first_page():
    try:
        import asyncpg
    except ImportError:  # pragma: no cover
        asyncpg = None
    if asyncpg is None or not DSN:
        pytest.skip("declared skip (not a pass): no live PostgreSQL DSN")
    import api.main  # noqa: F401 - routers are imported through the app, never before it
    from api.routers.tasks import task_list_filters

    async def scenario():
        conn = await asyncpg.connect(DSN)
        schema = "perf04_" + uuid.uuid4().hex[:12]
        try:
            await conn.execute(f'CREATE SCHEMA "{schema}"')
            await conn.execute(f'SET search_path TO "{schema}"')
            await conn.execute(
                "CREATE TABLE field_tasks (task_id text PRIMARY KEY, field_id text,"
                " task_type text, priority int, status text, recommended_date date,"
                " created_at timestamptz DEFAULT now())"
            )
            # 1001 tasks with identical sort keys except task_id: only the tie-breaker orders.
            await conn.execute(
                "INSERT INTO field_tasks (task_id, field_id, task_type, priority, status)"
                " SELECT 't' || lpad(g::text, 4, '0'), 'f1',"
                " CASE WHEN g % 10 = 0 THEN 'irrigation' ELSE 'scouting' END, 2,"
                " CASE WHEN g = 1001 THEN 'in_progress' WHEN g % 2 = 0 THEN 'completed'"
                " ELSE 'pending' END FROM generate_series(1, 1001) g"
            )

            async def page(status, task_type, limit, offset):
                scope_where, scope_args, where, args = task_list_filters(None, task_type, status)
                total = await conn.fetchval(f"SELECT COUNT(*) FROM field_tasks {where}", *args)
                rows = await conn.fetch(
                    f"SELECT task_id FROM field_tasks {where}{ORDER}"
                    f" LIMIT ${len(args) + 1} OFFSET ${len(args) + 2}",
                    *args,
                    limit,
                    offset,
                )
                counts = {
                    r["status"]: r["n"]
                    for r in await conn.fetch(
                        f"SELECT status, COUNT(*) AS n FROM field_tasks {scope_where}GROUP BY status",
                        *scope_args,
                    )
                }
                return total, [r["task_id"] for r in rows], counts

            seen: list[str] = []
            offset = 0
            while True:
                total, ids, counts = await page(None, None, 50, offset)
                assert len(ids) <= 50
                seen.extend(ids)
                offset += 50
                if offset >= total:
                    break
            assert total == 1001 and len(seen) == 1001 and len(set(seen)) == 1001
            assert counts == {"pending": 500, "completed": 500, "in_progress": 1}

            # The single in_progress task sorts last; the status filter still finds it on page 1.
            total, ids, counts = await page("in_progress", None, 50, 0)
            assert (total, ids) == (1, ["t1001"])
            # Counts stay those of the whole list while a status filter is applied.
            assert counts == {"pending": 500, "completed": 500, "in_progress": 1}

            total, ids, counts = await page("completed", "irrigation", 50, 0)
            assert total == 100 and len(ids) == 50
            assert counts == {"completed": 100}
        finally:
            await conn.execute(f'DROP SCHEMA IF EXISTS "{schema}" CASCADE')
            await conn.close()

    asyncio.run(scenario())
