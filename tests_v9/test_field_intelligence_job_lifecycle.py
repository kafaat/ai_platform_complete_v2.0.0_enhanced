"""PERF-06 — field-intelligence jobs expire, the registry is capped, running jobs are kept."""

from __future__ import annotations

import uuid

import pytest
from fastapi import HTTPException

pytestmark = pytest.mark.unit


def _user(tenant: str | None = None):
    from api.main import UserRole, UserSchema

    return UserSchema(
        user_id=str(uuid.uuid4()),
        tenant_id=tenant or str(uuid.uuid4()),
        email="farmer@example.test",
        name_ar="مزارع",
        role=UserRole.OWNER,
    )


@pytest.fixture
def jobs(monkeypatch):
    from api.routers import field_intelligence as router

    monkeypatch.setattr(router, "_FIELD_INTELLIGENCE_JOBS", {})
    monkeypatch.setattr(router, "_EXPIRED_JOBS", {})
    monkeypatch.setattr(router, "_JOB_RESULT_TTL_S", 900.0)
    monkeypatch.setattr(router, "_JOB_MAX_ENTRIES", 3)
    clock = {"now": 100.0}
    monkeypatch.setattr(router.time, "monotonic", lambda: clock["now"])
    router.clock = clock
    return router


def _add(router, job_id, tenant, status="running"):
    router._FIELD_INTELLIGENCE_JOBS[job_id] = {
        "job_id": job_id,
        "status": "running",
        "field_id": "f1",
        "tenant_id": tenant,
        "created_at": "t",
        "updated_at": "t",
        "result": {"large": "payload"},
    }
    if status != "running":
        router._patch_job(job_id, status=status)


def test_a_finished_job_expires_after_its_ttl_and_answers_410_to_its_tenant_only(jobs):
    owner, stranger = _user(), _user()
    _add(jobs, "fia_done", str(owner.tenant_id), status="completed")
    assert jobs._authorize_job("fia_done", owner)["status"] == "completed"
    jobs.clock["now"] += 901
    with pytest.raises(HTTPException) as gone:
        jobs._authorize_job("fia_done", owner)
    assert (gone.value.status_code, gone.value.detail) == (410, "field_intelligence_job_expired")
    assert "fia_done" not in jobs._FIELD_INTELLIGENCE_JOBS  # the result is released
    # Another tenant learns nothing: same answer as an id that never existed.
    with pytest.raises(HTTPException) as hidden:
        jobs._authorize_job("fia_done", stranger)
    assert hidden.value.status_code == 404
    with pytest.raises(HTTPException) as unknown:
        jobs._authorize_job("fia_never", owner)
    assert unknown.value.status_code == 404


def test_a_running_job_is_never_expired_however_old(jobs):
    owner = _user()
    _add(jobs, "fia_run", str(owner.tenant_id))
    jobs.clock["now"] += 10_000
    assert jobs._authorize_job("fia_run", owner)["status"] == "running"


def test_the_cap_evicts_the_oldest_finished_job_and_keeps_running_ones(jobs):
    tenant = str(uuid.uuid4())
    _add(jobs, "fia_a", tenant, status="completed")
    jobs.clock["now"] += 1
    _add(jobs, "fia_b", tenant, status="failed")
    _add(jobs, "fia_run1", tenant)
    _add(jobs, "fia_run2", tenant)
    jobs._prune_jobs()
    assert sorted(jobs._FIELD_INTELLIGENCE_JOBS) == ["fia_b", "fia_run1", "fia_run2"]
    assert jobs._EXPIRED_JOBS == {"fia_a": tenant}


def test_a_registry_full_of_running_jobs_refuses_a_new_one_with_429(jobs):
    import asyncio

    from fastapi import BackgroundTasks

    owner = _user()
    for i in range(3):
        _add(jobs, f"fia_run{i}", str(owner.tenant_id))
    with pytest.raises(HTTPException) as full:
        asyncio.run(
            jobs.field_intelligence_analyze(
                BackgroundTasks(), field_id="f1", authorization=None, user=owner
            )
        )
    assert full.value.status_code == 429
    assert full.value.detail == "field_intelligence_job_capacity_reached"
    assert len(jobs._FIELD_INTELLIGENCE_JOBS) == 3

    jobs._patch_job("fia_run0", status="cancelled")
    jobs.clock["now"] += 901
    created = asyncio.run(
        jobs.field_intelligence_analyze(
            BackgroundTasks(), field_id="f1", authorization=None, user=owner
        )
    )
    assert created["status"] == "queued"


def test_a_registry_full_of_fresh_finished_results_still_admits_new_work(jobs):
    """Review R-P01: eviction ran only above the cap while admission refused at the cap, so
    three unexpired finished results blocked every new analysis until the TTL."""
    import asyncio

    from fastapi import BackgroundTasks

    owner = _user()
    tenant = str(owner.tenant_id)
    for i in range(3):
        _add(jobs, f"fia_done{i}", tenant, status="completed")
        jobs.clock["now"] += 1
    created = asyncio.run(
        jobs.field_intelligence_analyze(
            BackgroundTasks(), field_id="f1", authorization=None, user=owner
        )
    )
    assert created["status"] == "queued"
    # Exactly the oldest result made room; it answers 410, the others are still readable.
    assert jobs._EXPIRED_JOBS == {"fia_done0": tenant}
    assert len(jobs._FIELD_INTELLIGENCE_JOBS) == 3
    assert jobs._authorize_job("fia_done2", owner)["status"] == "completed"


def test_the_tombstone_list_is_itself_bounded(jobs, monkeypatch):
    monkeypatch.setattr(jobs, "_JOB_TOMBSTONE_MAX", 2)
    for i in range(5):
        _add(jobs, f"fia_{i}", "t", status="completed")
        jobs._expire_job(f"fia_{i}")
    assert list(jobs._EXPIRED_JOBS) == ["fia_3", "fia_4"]
