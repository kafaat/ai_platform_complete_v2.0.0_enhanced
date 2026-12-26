"""DATA-01 PR-1 live: the owner's task authority on a migrated PostgreSQL, as NOBYPASSRLS.

Create and update run through the real store functions in one tenant transaction. Measured: one
outbox row per committed write and none for a replay or a refusal; the transition rule in the
UPDATE's condition; the row version; tenant isolation; the point-in-field check; two concurrent
creates with one key give one task and one event; a rolled-back transaction leaves neither.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
import uuid
from datetime import UTC, datetime

import pytest

pytestmark = [pytest.mark.integration]

# Switch read before any import (test_certification_switch_precedes_importorskip): on the
# certifying CI step a missing dependency or an unset database fails the run, not a skip.
_CERTIFICATION_REQUIRED = os.getenv("FIELD_TASK_AUTHORITY_CERTIFICATION_REQUIRED") == "1"
asyncpg = (
    importlib.import_module("asyncpg")
    if _CERTIFICATION_REQUIRED
    else pytest.importorskip("asyncpg")
)
ADMIN = os.getenv("TEST_DATABASE_ADMIN_URL") or ""
APP = os.getenv("TEST_DATABASE_URL") or ""
if _CERTIFICATION_REQUIRED and not (ADMIN and APP):
    raise RuntimeError(
        "FIELD_TASK_AUTHORITY_CERTIFICATION_REQUIRED=1 needs TEST_DATABASE_ADMIN_URL and"
        " TEST_DATABASE_URL (the restricted role)"
    )
pytestmark.append(
    pytest.mark.skipif(not (ADMIN and APP), reason="declared skip (not a pass): no database")
)

import fm_task_authority as fa  # noqa: E402
from fastapi import HTTPException  # noqa: E402

SQUARE = json.dumps(
    {
        "type": "Polygon",
        "coordinates": [[[44, 15], [44.01, 15], [44.01, 15.01], [44, 15.01], [44, 15]]],
    }
)


async def _field(admin, tenant):
    field = f"f-{uuid.uuid4().hex[:10]}"
    await admin.execute(
        "INSERT INTO fields (field_id, name, tenant_id, geometry) VALUES ($1, $1, $2::uuid, $3::jsonb)",
        field,
        tenant,
        SQUARE,
    )
    return field


async def _tx(tenant, work):
    conn = await asyncpg.connect(APP)
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
            return await work(conn)
    finally:
        await conn.close()


async def _events(admin, task_id):
    rows = await admin.fetch(
        "SELECT event_type, payload FROM field_task_event_outbox WHERE task_id=$1::uuid"
        " ORDER BY created_at",
        task_id,
    )
    return [(r["event_type"], json.loads(r["payload"])) for r in rows]


def _create(field, **over):
    return fa.TaskCreateRequest(
        field_id=field,
        task_type="irrigation",
        source_event_type="weather_operation_plan",
        event_payload={"operation": "irrigation"},
        **over,
    )


def run(coro):
    return asyncio.run(coro)


def test_create_writes_one_task_and_one_event_and_a_replay_writes_nothing():
    async def go():
        admin = await asyncpg.connect(ADMIN)
        try:
            tenant = str(uuid.uuid4())
            field = await _field(admin, tenant)
            req, key = _create(field), "k-" + uuid.uuid4().hex
            first = await _tx(
                tenant,
                lambda c: fa.store_create(
                    c, tenant, req, key, fa.request_digest(req), "sahool-platform"
                ),
            )
            again = await _tx(
                tenant,
                lambda c: fa.store_create(
                    c, tenant, req, key, fa.request_digest(req), "sahool-platform"
                ),
            )
            other = _create(field, priority=1)
            with pytest.raises(fa.TaskConflict) as caught:
                await _tx(
                    tenant,
                    lambda c: fa.store_create(
                        c, tenant, other, key, fa.request_digest(other), None
                    ),
                )
            return first, again, caught.value.code, await _events(admin, first[0]["task_id"])
        finally:
            await admin.close()

    first, again, code, events = run(go())
    assert first[1] is False and again[1] is True and first[0]["task_id"] == again[0]["task_id"]
    assert code == "idempotency_key_reused_with_different_request"
    assert events == [
        (
            "TASK_CREATED",
            {
                "field_id": first[0]["field_id"],
                "source": "weather_operation_plan",
                "operation": "irrigation",
            },
        )
    ]


def test_a_replay_and_a_changed_request_learn_the_decision_the_task_was_made_from():
    """The caller recorded a decision before the first request; its own newer one is not the task's."""

    async def go():
        admin = await asyncpg.connect(ADMIN)
        try:
            tenant = str(uuid.uuid4())
            field = await _field(admin, tenant)
            key = "k-" + uuid.uuid4().hex

            def ask(decision, **over):
                payload = {"decision_id": decision, "operation": "irrigation"}
                req = _create(field, **over)
                req.event_payload = payload
                digest = fa.request_digest(req)
                return _tx(tenant, lambda c: fa.store_create(c, tenant, req, key, digest, None))

            first, again = await ask("d-1"), await ask("d-1")
            with pytest.raises(fa.TaskConflict) as caught:
                await ask("d-2", priority=1)
            return first, again, caught.value
        finally:
            await admin.close()

    first, again, refused = run(go())
    assert (first[1], again[1], again[0]["decision_id"]) == (False, True, "d-1")
    assert refused.code == "idempotency_key_reused_with_different_request"
    assert refused.detail["decision_id"] == "d-1"


def test_a_task_or_an_update_that_cites_advice_writes_nothing_and_a_cancel_is_written():
    async def go():
        admin = await asyncpg.connect(ADMIN)
        try:
            tenant = str(uuid.uuid4())
            field = await _field(admin, tenant)
            cited = {"notes": f"ai_advice:{uuid.uuid4()}"}

            async def create(**over):
                req, key = _create(field, **over), "k-" + uuid.uuid4().hex
                digest = fa.request_digest(req)
                return await _tx(
                    tenant, lambda c: fa.store_create(c, tenant, req, key, digest, None)
                )

            async def update(task_id, **body):
                req = fa.TaskUpdateRequest(**body)
                return await _tx(tenant, lambda c: fa.store_update(c, tenant, task_id, req, None))

            with pytest.raises(HTTPException) as refused_create:
                await create(**cited)
            before = await admin.fetchval(
                "SELECT count(*) FROM field_tasks WHERE tenant_id=$1::uuid", tenant
            )
            task_id = str((await create())[0]["task_id"])
            with pytest.raises(HTTPException) as refused_update:
                await update(task_id, status="in_progress", **cited)
            sql = "SELECT status, notes FROM field_tasks WHERE task_id=$1::uuid"
            kept = tuple(await admin.fetchrow(sql, task_id))
            await update(task_id, status="cancelled", **cited)
            return refused_create, before, refused_update, kept, await admin.fetchval(sql, task_id)
        finally:
            await admin.close()

    refused_create, before, refused_update, kept, status = run(go())
    for refused in (refused_create, refused_update):
        assert refused.value.status_code == 422
        assert refused.value.detail["reason"] == "advice_requires_governed_decision"
    assert (before, kept, status) == (0, ("pending", None), "cancelled")


def test_the_point_must_lie_in_the_field():
    async def go():
        admin = await asyncpg.connect(ADMIN)
        try:
            tenant = str(uuid.uuid4())
            field = await _field(admin, tenant)
            inside = _create(field, lat=15.005, lon=44.005)
            outside = _create(field, lat=15.5, lon=44.5)
            ok = await _tx(
                tenant,
                lambda c: fa.store_create(
                    c, tenant, inside, "k-" + uuid.uuid4().hex, fa.request_digest(inside), None
                ),
            )
            with pytest.raises(fa.TaskConflict) as caught:
                await _tx(
                    tenant,
                    lambda c: fa.store_create(
                        c,
                        tenant,
                        outside,
                        "k-" + uuid.uuid4().hex,
                        fa.request_digest(outside),
                        None,
                    ),
                )
            return ok, caught.value.code
        finally:
            await admin.close()

    ok, code = run(go())
    assert ok[1] is False and code == "point_outside_field"


def test_updates_follow_the_rule_and_write_one_event_per_real_change():
    async def go():
        admin = await asyncpg.connect(ADMIN)
        try:
            tenant = str(uuid.uuid4())
            field = await _field(admin, tenant)
            req = _create(field)
            task, _ = await _tx(
                tenant,
                lambda c: fa.store_create(
                    c, tenant, req, "k-" + uuid.uuid4().hex, fa.request_digest(req), None
                ),
            )
            tid = task["task_id"]

            def upd(**kw):
                return _tx(
                    tenant,
                    lambda c: fa.store_update(
                        c, tenant, tid, fa.TaskUpdateRequest(**kw), "sahool-platform"
                    ),
                )

            done, w1 = await upd(status="completed")
            _, w2 = await upd(status="completed")  # replay: nothing written
            with pytest.raises(fa.TaskConflict) as illegal:
                await upd(status="cancelled")  # completed -> cancelled is refused
            reopened, w3 = await upd(status="pending")
            with pytest.raises(fa.TaskConflict) as stale:
                await upd(
                    notes="late", expected_updated_at=datetime.fromisoformat(done["updated_at"])
                )
            return (
                (w1, w2, w3),
                done,
                reopened,
                illegal.value.code,
                stale.value.code,
                await _events(admin, tid),
            )
        finally:
            await admin.close()

    written, done, reopened, illegal, stale, events = run(go())
    assert written == (True, False, True)
    assert done["completed_at"] is not None and reopened["completed_at"] is None
    assert illegal == "illegal_task_transition" and stale == "task_changed_since_read"
    assert [e for e, _ in events] == ["TASK_CREATED", "TASK_UPDATED", "TASK_UPDATED"]


def test_another_tenant_cannot_update_or_see_the_task():
    async def go():
        admin = await asyncpg.connect(ADMIN)
        try:
            tenant, other = str(uuid.uuid4()), str(uuid.uuid4())
            field = await _field(admin, tenant)
            req = _create(field)
            task, _ = await _tx(
                tenant,
                lambda c: fa.store_create(
                    c, tenant, req, "k-" + uuid.uuid4().hex, fa.request_digest(req), None
                ),
            )
            with pytest.raises(fa.TaskNotFound):
                await _tx(
                    other,
                    lambda c: fa.store_update(
                        c, other, task["task_id"], fa.TaskUpdateRequest(notes="x"), None
                    ),
                )
            foreign = _create(field)
            with pytest.raises(fa.TaskNotFound):
                await _tx(
                    other,
                    lambda c: fa.store_create(
                        c, other, foreign, "k-" + uuid.uuid4().hex, fa.request_digest(foreign), None
                    ),
                )
            return await _events(admin, task["task_id"])
        finally:
            await admin.close()

    assert [e for e, _ in run(go())] == ["TASK_CREATED"]


def test_concurrent_creates_with_one_key_give_one_task_and_one_event():
    async def go():
        admin = await asyncpg.connect(ADMIN)
        try:
            tenant = str(uuid.uuid4())
            field = await _field(admin, tenant)
            req, key = _create(field), "k-" + uuid.uuid4().hex
            results = await asyncio.gather(
                *(
                    _tx(
                        tenant,
                        lambda c: fa.store_create(
                            c, tenant, req, key, fa.request_digest(req), None
                        ),
                    )
                    for _ in range(5)
                )
            )
            ids = {t["task_id"] for t, _ in results}
            count = await admin.fetchval(
                "SELECT count(*) FROM field_task_event_outbox o JOIN field_tasks t USING (task_id)"
                " WHERE t.tenant_id=$1::uuid",
                tenant,
            )
            return ids, sorted(r for _, r in results), count
        finally:
            await admin.close()

    ids, replays, count = run(go())
    assert len(ids) == 1 and replays == [False, True, True, True, True] and count == 1


def test_a_rolled_back_write_leaves_no_task_and_no_event():
    class Boom(Exception):
        pass

    async def go():
        admin = await asyncpg.connect(ADMIN)
        try:
            tenant = str(uuid.uuid4())
            field = await _field(admin, tenant)
            req = _create(field)

            async def work(c):
                await fa.store_create(
                    c, tenant, req, "k-" + uuid.uuid4().hex, fa.request_digest(req), None
                )
                raise Boom

            with pytest.raises(Boom):
                await _tx(tenant, work)
            tasks = await admin.fetchval(
                "SELECT count(*) FROM field_tasks WHERE field_id=$1", field
            )
            events = await admin.fetchval(
                "SELECT count(*) FROM field_task_event_outbox WHERE tenant_id=$1::uuid", tenant
            )
            return tasks, events
        finally:
            await admin.close()

    assert run(go()) == (0, 0)


def test_the_relay_reads_pending_events_per_tenant_and_an_ack_is_idempotent():
    async def go():
        admin = await asyncpg.connect(ADMIN)
        try:
            tenant, other = str(uuid.uuid4()), str(uuid.uuid4())
            field = await _field(admin, tenant)
            req = _create(field)
            await _tx(
                tenant,
                lambda c: fa.store_create(
                    c, tenant, req, "k-" + uuid.uuid4().hex, fa.request_digest(req), None
                ),
            )
            second = _create(field, priority=1)
            await _tx(
                tenant,
                lambda c: fa.store_create(
                    c, tenant, second, "k-" + uuid.uuid4().hex, fa.request_digest(second), None
                ),
            )
            mine = await _tx(tenant, fa.store_pending_events)
            theirs = await _tx(other, fa.store_pending_events)
            ids = [uuid.UUID(e["event_id"]) for e in mine]
            # An ack marks only the events it names: the other pending event stays pending.
            first = await _tx(tenant, lambda c: fa.store_ack_events(c, ids[:1]))
            partial = [e["event_id"] for e in await _tx(tenant, fa.store_pending_events)]
            again = await _tx(tenant, lambda c: fa.store_ack_events(c, ids[:1]))
            rest = await _tx(tenant, lambda c: fa.store_ack_events(c, ids))
            left = await _tx(tenant, fa.store_pending_events)
            return len(mine), theirs, first, partial, again, rest, left, [str(i) for i in ids]
        finally:
            await admin.close()

    count, theirs, first, partial, again, rest, left, ids = run(go())
    assert (count, theirs, first, again, rest, left) == (2, [], 1, 0, 1, [])
    assert partial == ids[1:]


assert datetime.now(UTC)
