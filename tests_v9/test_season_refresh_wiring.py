"""Season refresh must be reachable and its failures must be observable."""

from __future__ import annotations

import sys
from contextlib import asynccontextmanager
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.unit
PLATFORM = str(Path(__file__).resolve().parents[1] / "services" / "sahool-platform")


@pytest.mark.asyncio
async def test_default_scheduler_registers_and_runs_the_season_refresh(monkeypatch):
    monkeypatch.syspath_prepend(PLATFORM)
    from api import scheduler as module

    jobs_pool = object()
    service = module.Scheduler()
    refresh = AsyncMock()
    monkeypatch.setattr(module, "scheduler", service)
    monkeypatch.setattr(module, "run_season_learning_refresh", refresh)
    monkeypatch.setattr(module, "cluster_singleton", lambda task, **_: task)
    import api

    main = SimpleNamespace(_JOBS_POOL=jobs_pool)
    monkeypatch.setattr(api, "main", main, raising=False)
    monkeypatch.setitem(sys.modules, "api.main", main)
    module.register_default_tasks()
    task = service._tasks["season_learning_refresh"]
    assert task.enabled and task.interval_seconds == 60
    await task.fn()
    refresh.assert_awaited_once_with(jobs_pool)


@pytest.mark.asyncio
async def test_overdue_findings_are_looked_for_every_hour(monkeypatch):
    monkeypatch.syspath_prepend(PLATFORM)
    import api
    from api import scheduler as module

    jobs_pool, service, look = object(), module.Scheduler(), AsyncMock()
    alone = {}

    def one_replica_at_a_time(task, *, task_name, pool_getter):
        alone[task_name] = pool_getter
        return task

    monkeypatch.setattr(module, "scheduler", service)
    monkeypatch.setattr(module, "alert_overdue_findings", look)
    monkeypatch.setattr(module, "cluster_singleton", one_replica_at_a_time)
    main = SimpleNamespace(_JOBS_POOL=jobs_pool)
    monkeypatch.setattr(api, "main", main, raising=False)
    monkeypatch.setitem(sys.modules, "api.main", main)
    module.register_default_tasks()
    task = service._tasks["overdue_corrective_findings"]
    assert task.enabled and task.interval_seconds == 3600
    await task.fn()
    look.assert_awaited_once_with(jobs_pool)
    assert alone["overdue_corrective_findings"]() is jobs_pool


@pytest.mark.asyncio
async def test_a_stored_ndvi_is_asked_about_every_hour(monkeypatch):
    monkeypatch.syspath_prepend(PLATFORM)
    import api
    from api import imagery_automation as imagery
    from api import scheduler as module

    jobs_pool, service, look, alone = object(), module.Scheduler(), AsyncMock(return_value=1), {}

    def one_replica_at_a_time(task, *, task_name, pool_getter):
        alone[task_name] = pool_getter
        return task

    monkeypatch.setattr(module, "scheduler", service)
    monkeypatch.setattr(imagery.imagery_automation, "recheck_stored_ndvi", look)
    monkeypatch.setattr(module, "cluster_singleton", one_replica_at_a_time)
    main = SimpleNamespace(_JOBS_POOL=jobs_pool)
    monkeypatch.setattr(api, "main", main, raising=False)
    monkeypatch.setitem(sys.modules, "api.main", main)
    module.register_default_tasks()
    assert "recheck_stored_ndvi" not in service._tasks, "without imagery there is none to ask about"
    module.register_default_tasks(scan_new_imagery=AsyncMock())
    task = service._tasks["recheck_stored_ndvi"]
    assert task.enabled and task.interval_seconds == 3600
    await task.fn()
    look.assert_awaited_once_with()
    assert alone["recheck_stored_ndvi"]() is jobs_pool


@pytest.mark.asyncio
async def test_refresh_connection_failure_is_visible_to_the_scheduler(monkeypatch):
    monkeypatch.syspath_prepend(PLATFORM)
    from api import platform_runtime, scheduler

    @asynccontextmanager
    async def acquire():
        yield SimpleNamespace(
            fetch=AsyncMock(return_value=[{"tenant_id": "00000000-0000-0000-0000-000000000001"}])
        )

    monkeypatch.setattr(platform_runtime, "_DB_POOL", None)  # the tenant's own connection fails
    with pytest.raises(RuntimeError, match="season learning refresh deferred"):
        await scheduler.run_season_learning_refresh(SimpleNamespace(acquire=acquire))


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "table", ["season_learning_refresh_requests", "season_learning_event_aliases"]
)
async def test_worker_preflight_requires_each_refresh_relation(monkeypatch, table):
    monkeypatch.syspath_prepend(PLATFORM)
    from workers import canonical_execution_learning_worker as worker

    async def missing(sql, tables):
        assert table in tables
        return [{"name": table}]

    conn = SimpleNamespace(fetch=missing, close=AsyncMock())
    connect = AsyncMock(return_value=conn)
    broker = AsyncMock()
    monkeypatch.setitem(sys.modules, "asyncpg", SimpleNamespace(connect=connect))
    monkeypatch.setitem(sys.modules, "nats", SimpleNamespace(connect=broker))
    monkeypatch.setenv("DATABASE_URL", "test")
    monkeypatch.setenv("FEATURE_NATS_PUBLISHERS", "true")
    with pytest.raises(RuntimeError, match=f"missing runtime tables: {table}"):
        await worker.preflight()
    conn.close.assert_awaited_once_with()
    broker.assert_not_awaited()
