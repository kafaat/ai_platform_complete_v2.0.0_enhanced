"""D01 field water ledger source contracts on migrated, disposable PostgreSQL."""

import asyncio
import os
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from uuid import uuid4

import pytest

sys.path.insert(0, str(Path(__file__).resolve().parents[1] / "services/sahool-platform"))
pytestmark = pytest.mark.integration


def _run(case):
    if not os.getenv("TEST_DATABASE_URL") or not os.getenv("TEST_DATABASE_ADMIN_URL"):
        pytest.skip("requires disposable PostgreSQL and an RLS role")
    import asyncpg
    import httpx
    from api import platform_runtime
    from api.routers import irrigation, water_ledger
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI

    async def run():
        admin = await asyncpg.connect(os.environ["TEST_DATABASE_ADMIN_URL"])
        pool = await asyncpg.create_pool(os.environ["TEST_DATABASE_URL"], min_size=1, max_size=5)
        previous = platform_runtime._DB_POOL
        platform_runtime._DB_POOL = pool
        app = FastAPI()
        app.include_router(water_ledger.router)
        app.include_router(irrigation.router)
        tenants = [str(uuid4()) for _ in range(2)]
        fields = [f"f-{uuid4().hex}" for _ in range(3)]
        farms = [f"farm-{uuid4().hex}" for _ in range(3)]
        ids = [str(uuid4()) for _ in range(4)]
        actor = [0, 0, "owner"]

        def current():
            return UserSchema(ids[actor[1]], tenants[actor[0]], UserRole(actor[2]), "water")

        app.dependency_overrides[platform_runtime.get_current_user] = current
        try:
            assert not await pool.fetchval(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
            )
            for index, field in enumerate(fields):
                tenant = tenants[int(index == 2)]
                await admin.execute(
                    "INSERT INTO farms(farm_id,tenant_id,name) VALUES($1,$2,'test')",
                    farms[index],
                    tenant,
                )
                await admin.execute(
                    "INSERT INTO fields(field_id,tenant_id,farm_id,name) VALUES($1,$2,$3,'test')",
                    field,
                    tenant,
                    farms[index],
                )
            for person in ids[1:]:
                await admin.execute(
                    "INSERT INTO farm_access_grants(tenant_id,user_id,farm_id,granted_by) "
                    "VALUES ($1,$2,$3,'journey')",
                    tenants[0],
                    person,
                    farms[0],
                )
            async with httpx.AsyncClient(
                transport=httpx.ASGITransport(app=app), base_url="http://local"
            ) as client:
                await case(client, admin, fields, actor)
        finally:
            platform_runtime._DB_POOL = previous
            for table in (
                "irrigation_water_quality_samples",
                "field_irrigation_source_assignments",
                "irrigation_water_sources",
                "irrigation_projects",
                "commands",
                "farm_access_grants",
                "fields",
                "farms",
            ):
                await admin.execute(f"DELETE FROM {table} WHERE tenant_id=ANY($1::uuid[])", tenants)
            await pool.close()
            await admin.close()

    asyncio.run(run())


def path(field):
    return f"/api/v1/fields/{field}/water-ledger"


async def post(client, field, data, key=None):
    return await client.post(
        path(field), json=data, headers={"Idempotency-Key": key or str(uuid4())}
    )


def registration(name):
    return dict(
        source_action="register",
        name=name,
        source_type="well",
        maximum_allowed_ec_ds_m="3",
        limit_ref="spec-1",
    )


async def create(client, field, name):
    response = await post(client, field, registration(name))
    assert response.status_code == 200, response.text
    return response.json()["source_id"]


async def view(client, field):
    response = await client.get(path(field) + "?view=sources")
    assert response.status_code == 200, response.text
    return response.json()


def mix(version, *pairs):
    return {
        "source_action": "replace_mix",
        "expected_revision": version,
        "sources": [{"source_id": k, "mixing_ratio": v} for k, v in pairs],
    }


def test_d01_creation_replay_and_binding_only():
    async def case(client, db, fields, actor):
        field = fields[0]
        key = str(uuid4())
        req = registration("first")
        a = await post(client, field, req, key)
        assert a.status_code == 200, a.text
        assert a.json() == (await post(client, field, req, key)).json()
        assert (await post(client, field, registration("edited"), key)).status_code == 409
        assert (await client.post(path(field), json=req)).status_code == 400
        assert (await post(client, field, {**req, "ledger_date": "2026-01-01"})).status_code == 422
        state = await view(client, field)
        assert len(state["sources"]) == 1 and not state["assignments"]
        assert not await db.fetchval(
            "SELECT EXISTS (SELECT 1 FROM irrigation_water_allocations WHERE water_source_id=$1)",
            a.json()["source_id"],
        )

    _run(case)


def test_d01_refuses_cross_farm_and_tenant_and_retired():
    async def case(client, db, fields, actor):
        a, b, other = fields
        source = await create(client, a, "own")
        foreign = await create(client, b, "another farm")
        actor[:] = [1, 0, "owner"]
        alien = await create(client, other, "other tenant")
        actor[:] = [0, 1, "manager"]
        for field in (b, other):
            assert (await client.get(path(field) + "?view=sources")).status_code == 404
        await db.execute(
            "UPDATE irrigation_projects SET lifecycle_state='retired' "
            "WHERE id=(SELECT project_id FROM irrigation_water_sources WHERE id=$1)",
            source,
        )
        state = await view(client, a)
        assert not state["sources"][0]["selectable"]
        for sid in (source, foreign, alien):
            result = await post(client, a, mix(state["revision"], (sid, 1)))
            assert result.status_code == 409
        assert not (await view(client, a))["assignments"]

    _run(case)


def test_d01_simultaneous_edits_and_half_open_history():
    async def case(client, db, fields, actor):
        f = fields[0]
        a, b = [await create(client, f, name) for name in ("a", "b")]
        initial = (await view(client, f))["revision"]
        for entries in [[], [(a, 50), (b, 50)], [(a, 0.2)], [(a, 0.5), (a, 0.5)]]:
            assert (await post(client, f, mix(initial, *entries))).status_code == 422
        first = await post(client, f, mix(initial, (a, "0.3"), (b, "0.7")))
        state = await view(client, f)
        assert first.json()["revision"] == state["revision"]
        assert [float(s["mixing_ratio"]) for s in state["assignments"]] == [0.3, 0.7]
        edits = await asyncio.gather(
            *(post(client, f, mix(state["revision"], (s, 1))) for s in (a, b))
        )
        assert sorted(r.status_code for r in edits) == [200, 409]
        latest = await view(client, f)
        assert len(latest["assignments"]) == 1
        assert latest["revision"] == next(
            r.json()["revision"] for r in edits if r.status_code == 200
        )
        assert (
            await db.fetchval(
                "SELECT count(*) FROM field_irrigation_source_assignments WHERE field_id=$1 AND valid_to=$2",
                f,
                datetime.fromisoformat(latest["assignments"][0]["valid_from"]),
            )
            == 2
        )

    _run(case)


async def _bound(client, field):
    sid = await create(client, field, "water")
    rev = (await view(client, field))["revision"]
    response = await post(client, field, mix(rev, (sid, 1)))
    assert response.status_code == 200
    return (
        f"/api/v1/irrigation/water-sources/{sid}/quality-samples",
        dict(field_id=field, assignment_revision=response.json()["revision"]),
        sid,
    )


def _sample():
    return dict(
        quality="certified",
        sampled_at=(datetime.now(UTC) - timedelta(minutes=1)).isoformat(),
        ec_ds_m="4.5",
        ph="7",
        sar="2",
        laboratory="Water lab",
        report_ref="record 34",
    )


def test_d02_field_receipt_pending_review_then_reread_gate():
    async def case(client, db, fields, actor):
        f = fields[0]
        url, params, sid = await _bound(client, f)
        key = str(uuid4())
        sample = _sample()
        first = await post_sample(client, url, params, sample, key)
        assert first.status_code == 201, first.text
        assert first.json()["pending_second_approval"]
        assert (await post_sample(client, url, params, sample, key)).json() == first.json()
        assert (
            await db.fetchval(
                "SELECT count(*) FROM irrigation_water_quality_samples WHERE water_source_id=$1",
                sid,
            )
            == 1
        )
        before = await view(client, f)
        (pending,) = before["pending"]
        assert pending["report_ref"] == sample["report_ref"] and not pending["independent"]
        assert before["salinity_blocker"] and before["verdicts"][0]["blocking_reasons"]
        approve = {"approves_sample_id": pending["sample_id"]}
        assert (await post_sample(client, url, params, approve)).status_code == 403
        actor[:] = [0, 1, "manager"]
        assert (await view(client, f))["pending"][0]["independent"]
        result = await post_sample(client, url, params, approve)
        assert result.status_code == 201, result.text
        after = await view(client, f)
        assert after["pending"] == []
        (verdict,) = after["verdicts"]
        assert verdict["water_quality_sample_id"] == result.json()["sample_id"]
        assert verdict["status"] == "blocked" and verdict["blocking_reasons"]
        assert after["salinity_blocker"] == "water_salinity_gate_blocked"

    _run(case)


async def post_sample(client, url, params, data, key=None):
    return await client.post(
        url, params=params, json=data, headers={"Idempotency-Key": key or str(uuid4())}
    )


def test_d02_no_scope_downgrade_or_stale_field_sample():
    async def case(client, db, fields, actor):
        a, b, _ = fields
        url, params, sid = await _bound(client, a)
        foreign, other_params, _ = await _bound(client, b)
        actor[:] = [0, 1, "manager"]
        data = _sample()
        assert (await post_sample(client, foreign, other_params, data)).status_code == 404
        assert (await post_sample(client, foreign, {}, data)).status_code == 404
        assert (await post_sample(client, url, {}, data)).status_code == 422
        assert (await client.post(url, params=params, json=data)).status_code == 400
        for invalid in [
            dict(sodium_meq_l=20, calcium_meq_l=1, magnesium_meq_l=1),
            dict(laboratory=None),
            dict(sampled_at=(datetime.now(UTC) + timedelta(days=1)).isoformat()),
        ]:
            response = await post_sample(client, url, params, {**data, **invalid})
            assert response.status_code == 422, response.text
        replacement = await create(client, a, "other")
        changed = await post(client, a, mix(params["assignment_revision"], (replacement, 1)))
        assert changed.status_code == 200
        assert (await post_sample(client, url, params, data)).status_code == 409
        assert not await db.fetchval(
            "SELECT EXISTS(SELECT FROM irrigation_water_quality_samples WHERE water_source_id=$1)",
            sid,
        )

    _run(case)


def test_d02_cleared_source_does_not_clear_the_blend():
    async def case(client, db, fields, actor):
        f = fields[0]
        url, params, sid = await _bound(client, f)
        other = await create(client, f, "no sample")
        changed = await post(
            client, f, mix(params["assignment_revision"], (sid, 0.6), (other, 0.4))
        )
        params["assignment_revision"] = changed.json()["revision"]
        saved = await post_sample(client, url, params, {**_sample(), "ec_ds_m": "1"})
        assert saved.status_code == 201, saved.text
        state = await view(client, f)
        a, b = state["verdicts"]
        assert a["water_quality_sample_id"] == saved.json()["sample_id"]
        assert not a["blocking_reasons"] and b["blocking_reasons"]
        assert state["salinity_blocker"] and not state["pending"]

    _run(case)


def test_d02_blank_report_is_not_laboratory_evidence():
    async def case(client, db, fields, actor):
        url, params, sid = await _bound(client, fields[0])
        for item in ("laboratory", "report_ref"):
            response = await post_sample(client, url, params, {**_sample(), item: "  "})
            assert response.status_code == 422
            assert (
                response.json()["detail"]["error"]
                == "water_quality_decision_grade_needs_laboratory_report"
            )
        assert not await db.fetchval(
            "SELECT EXISTS(SELECT FROM irrigation_water_quality_samples WHERE water_source_id=$1)",
            sid,
        )

    _run(case)


def test_d01_a_planned_change_is_not_overwritten():
    async def case(client, db, fields, actor):
        f = fields[0]
        a, b = [await create(client, f, name) for name in ("a", "b")]
        await post(client, f, mix((await view(client, f))["revision"], (a, 1)))
        await db.execute(
            "UPDATE field_irrigation_source_assignments SET valid_to=now()+interval '5 days' "
            "WHERE field_id=$1",
            f,
        )
        refused = await post(client, f, mix((await view(client, f))["revision"], (b, 1)))
        assert refused.status_code == 409
        assert refused.json()["detail"] == "source_has_scheduled_change"
        assert (
            await db.fetchval(
                "SELECT count(*) FROM field_irrigation_source_assignments WHERE field_id=$1", f
            )
            == 1
        )

    _run(case)


def test_d01_one_name_names_one_source_on_a_farm():
    async def case(client, db, fields, actor):
        await create(client, fields[0], "North well")
        for name in ("North well", "north WELL"):
            refused = await post(client, fields[0], registration(name))
            assert refused.status_code == 409
            assert refused.json()["detail"] == "source_name_already_registered"
        # Another farm keeps its own names.
        await create(client, fields[1], "North well")

    _run(case)


_TO_THE_OTHER_FARM = """
    UPDATE irrigation_projects SET farm_id=(SELECT farm_id FROM fields WHERE field_id=$1)
     WHERE id=(SELECT project_id FROM irrigation_water_sources WHERE id=$2::uuid)
"""


def test_a_bound_source_moved_to_another_farm_is_neither_shown_nor_sampled():
    async def case(client, db, fields, actor):
        url, params, source = await _bound(client, fields[0])
        await db.execute(_TO_THE_OTHER_FARM, fields[1], source)
        shown = await client.get(path(fields[0]) + "?view=sources")
        assert shown.status_code == 409
        assert shown.json()["detail"] == "source_scope_requires_review"
        assert (await post_sample(client, url, params, _sample())).status_code == 404

    _run(case)


def test_d02_a_sample_is_taken_only_from_a_source_the_field_uses():
    async def case(client, db, fields, actor):
        url, params, used = await _bound(client, fields[0])
        spare = await create(client, fields[0], "spare")
        refused = await post_sample(client, url.replace(used, spare), params, _sample())
        assert refused.status_code == 409
        assert refused.json()["detail"] == "source_assignment_changed"
        assert (await post_sample(client, url, params, _sample())).status_code == 201

    _run(case)


def test_the_platforms_own_edit_takes_the_fields_lock_before_any_source_row():
    """v353: held elsewhere (a reservation), the edit answers 503. Its own lock does that, not the
    trigger's: the trigger waits without a limit."""

    async def case(client, db, fields, actor):
        f = fields[0]
        a, b = [await create(client, f, name) for name in ("a", "b")]
        assert (
            await post(client, f, mix((await view(client, f))["revision"], (a, 1)))
        ).status_code == 200
        before = await view(client, f)
        tenant = await db.fetchval("SELECT tenant_id::text FROM fields WHERE field_id=$1", f)
        async with db.transaction():
            await db.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                f"field-water-source:{tenant}:{f}",
            )
            # What this edit would need after the lock is held too: it must not get that far.
            await db.execute("SELECT 1 FROM irrigation_water_sources WHERE id=$1 FOR UPDATE", b)
            held = await asyncio.wait_for(post(client, f, mix(before["revision"], (b, 1))), 10)
        assert held.status_code == 503
        assert held.json()["detail"]["reason_code"] == "write_in_progress"
        assert (await view(client, f))["assignments"] == before["assignments"]
        assert (await post(client, f, mix(before["revision"], (b, 1)))).status_code == 200

    _run(case)


@pytest.mark.parametrize("held", ["field_lock", "source_row", "assignment_row"])
def test_the_platforms_own_edit_never_waits_once_it_holds_the_field(monkeypatch, held):
    """With farm scope on a stop needs the ``fields`` row, which the edit holds until it ends."""
    from api import idempotency

    monkeypatch.setattr(idempotency, "LOCK_WAIT_S", 20)

    async def case(client, db, fields, actor):
        f = fields[0]
        a = await create(client, f, "a")
        first = await post(client, f, mix((await view(client, f))["revision"], (a, 1)))
        change = mix(first.json()["revision"], (a, 1))
        async with db.transaction():
            if held == "field_lock":
                tenant = await db.fetchval(
                    "SELECT tenant_id::text FROM fields WHERE field_id=$1", f
                )
                await db.execute(
                    "SELECT pg_advisory_xact_lock(hashtextextended($1, 0))",
                    f"field-water-source:{tenant}:{f}",
                )
            elif held == "source_row":
                await db.execute("UPDATE irrigation_water_sources SET name='b' WHERE id=$1", a)
            else:
                await db.execute(
                    "SELECT 1 FROM field_irrigation_source_assignments WHERE field_id=$1 FOR SHARE",
                    f,
                )
            answer = await asyncio.wait_for(post(client, f, change), 5)
        assert answer.status_code == 503
        assert answer.json()["detail"]["reason_code"] == "write_in_progress"
        assert (await post(client, f, change)).status_code == 200

    _run(case)


def test_a_deadlock_ended_in_the_platforms_own_edit_is_try_again(monkeypatch):
    import asyncpg
    from api import irrigation_source_binding as binding

    async def case(client, db, fields, actor):
        f = fields[0]
        a = await create(client, f, "a")
        change = mix((await view(client, f))["revision"], (a, 1))
        with monkeypatch.context() as patch:

            def ended(_row):
                raise asyncpg.DeadlockDetectedError("deadlock detected")

            patch.setattr(binding, "_selectable", ended)
            answer = await post(client, f, change)
        assert answer.status_code == 503
        assert answer.json()["detail"]["reason_code"] == "write_in_progress"
        assert not (await view(client, f))["assignments"]

    _run(case)
