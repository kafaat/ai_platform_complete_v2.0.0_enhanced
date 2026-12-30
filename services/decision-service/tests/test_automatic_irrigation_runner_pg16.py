"""A sealed run opens its valve one numbered opening at a time, on PostgreSQL 16 (041, ADR-0060).

The real functions as the restricted NOBYPASSRLS role of the 033 fixture. Nothing here moves a
valve: the adapter's side is its claim and its receipt.
"""

from __future__ import annotations

import asyncio
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace
from uuid import uuid4

import asyncpg
import migration_runner as runner
import persistence
import pytest
import pytest_asyncio
from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey
from test_migration_033_pg16 import OTHER, TENANT
from test_migration_033_pg16 import database as database

from shared import water_ledger_version as ledger_versions
from shared.ai import advice_audit_receipt as receipts
from shared.automatic_irrigation_run import (
    FLAG,
    RECHECKED_KEYS,
    RUNNER_FLAG,
    SOURCE_KEY,
)

pytestmark = [pytest.mark.integration, pytest.mark.slow]

COUNT, DURATION, SOAK = 3, 600, 900


@pytest_asyncio.fixture
async def world(database, monkeypatch):
    assert (await runner.apply_migrations())["ok"]
    monkeypatch.setenv(FLAG, "1")
    monkeypatch.setenv(RUNNER_FLAG, "1")
    return World(database.admin)


class World:
    def __init__(self, admin):
        self.admin = admin

    async def plan(
        self,
        *,
        field="f-1",
        device="act-1",
        operation="automatic_irrigation",
        value=None,
        depth_limits=None,
        zones=(),
        reviewer="r",
        authorizer="m",
    ):
        """An approved, authorized plan as 003 and 004 store one."""
        tag = uuid4().hex
        signed = {
            "opening_count": COUNT,
            "opening_duration_sec": DURATION,
            "soak_sec": SOAK,
            "actuator_device_id": device,
        }
        version = (value or {}).get(ledger_versions.KEY)
        if version:
            signed.update(
                {"max_irrigation_mm": version["figures"]["deficit_mm"]}
                if depth_limits is None
                else depth_limits
            )
        run = SimpleNamespace(auth=f"a-{tag}", plan=f"p-{tag}", decision=f"d-{tag}", device=device)
        run.field = field
        await self.admin.execute(
            "INSERT INTO decision_record(decision_id,tenant_id,decision_type,stage,field_id,"
            "decision_value,review_state,candidate_lineage_id)"
            " VALUES($1,$2::uuid,'irrigation','candidate',$3,$4::jsonb,'approved',$1)",
            run.decision,
            TENANT,
            field,
            json.dumps(value or {}),
        )
        await self.admin.execute(
            "INSERT INTO decision_reviews(review_id,decision_id,tenant_id,action,previous_state,"
            "new_state,reason,reviewed_by,candidate_lineage_id,idempotency_key,request_hash,"
            "policy_version) VALUES($1,$1,$2::uuid,'approve','pending_approval','approved','ok',"
            "$3,$1,$1,$1,'p1')",
            run.decision,
            TENANT,
            reviewer,
        )
        await self.admin.execute(
            "INSERT INTO decision_execution_plans(execution_plan_id,tenant_id,decision_id,review_id,"
            "candidate_lineage_id,operation_type,status,idempotency_key,request_hash,created_by,"
            "required_resources,constraints,planned_start,planned_end,target_zone_ids)"
            " VALUES($1,$2::uuid,$3,$3,$3,$4,'planned',$1,$1,'p',$5::jsonb,$6::jsonb,"
            " now() - interval '3 hours', now() + interval '3 hours', $7::jsonb)",
            run.plan,
            TENANT,
            run.decision,
            operation,
            json.dumps([{"device_id": device}]),
            json.dumps(signed),
            json.dumps(list(zones)),
        )
        await self.admin.execute(
            "INSERT INTO decision_dispatch_authorizations(dispatch_authorization_id,tenant_id,"
            "execution_plan_id,decision_id,review_id,candidate_lineage_id,expected_plan_state,"
            "status,policy_version,weather_snapshot_id,resource_snapshot_id,authorization_reason,"
            "idempotency_key,request_hash,authorized_by) VALUES($1,$2::uuid,$3,$4,$4,$4,'planned',"
            "'authorized','p1','w1','r1','ok',$1,$1,$5)",
            run.auth,
            TENANT,
            run.plan,
            run.decision,
            authorizer,
        )
        return run

    async def ask(
        self,
        run,
        number=None,
        command="open",
        *,
        key=None,
        tenant=TENANT,
        outer=None,
        word=None,
        requester="runner",
        deadline=None,
        **inner,
    ):
        """The execute route. ``number`` is written as the platform writes it: in the payload."""
        said = {"device_id": run.device, "field_id": run.field}
        if command == "open":
            said["duration_sec"] = DURATION
        if number is not None:
            said["run_opening"] = number
        said |= inner
        payload = SimpleNamespace(
            execution_plan_id=run.plan,
            decision_id=run.decision,
            target_type="equipment",
            target_id=run.device,
            operation_type="automatic_irrigation",
            command_payload={"command": command, "payload": said, **(outer or {})},
            idempotency_key=key or f"run:{run.auth}:{number}:{command}",
        )
        return await persistence.create_execution_request(
            tenant_id=tenant,
            dispatch_authorization_id=run.auth,
            requested_by=requester,
            payload=payload,
            field_unchanged=word,
            advice_valid_until=deadline,
        )

    async def claim(self, request):
        return await persistence.claim_execution_request(
            tenant_id=TENANT,
            execution_request_id=request["execution_request_id"],
            adapter_id="actuator",
            adapter_kind="equipment",
            delivery_token="t" * 32,
        )

    async def delivered(self, request, *, status="accepted", ago=DURATION + SOAK + 1):
        """Claimed, answered by the device, and long enough ago."""
        claimed = await self.claim(request)
        assert claimed["status"] == "ok", claimed
        out = await persistence.record_execution_receipt(
            tenant_id=TENANT,
            execution_request_id=request["execution_request_id"],
            adapter_id="actuator",
            delivery_token="t" * 32,
            receipt_id=f"r-{uuid4().hex}",
            receipt_status=status,
            receipt_payload={"reason": "device_acked"},
        )
        assert out["status"] == "ok", out
        await self.claimed(request, ago)

    async def claimed(self, request, ago):
        async with self.admin.transaction():
            await self.admin.execute("SET LOCAL session_replication_role = replica")
            await self.admin.execute(
                "UPDATE decision_execution_delivery_attempts"
                " SET claimed_at = now() - $2 * interval '1 second' WHERE execution_request_id=$1",
                request["execution_request_id"],
                float(ago),
            )

    async def end(self, run, reason="emergency_stop", *, tenant=TENANT, last=None):
        return await persistence.end_automatic_run(
            tenant_id=tenant,
            dispatch_authorization_id=run.auth,
            reason=reason,
            ended_by="u-1",
            last_opening=last,
        )

    async def state(self, run, *, tenant=TENANT):
        return await persistence.get_execution_plan_state(
            tenant_id=tenant, execution_plan_id=run.plan
        )

    async def live(self, *, tenant=TENANT):
        found = await persistence.list_live_automatic_runs(tenant_id=tenant)
        return [item["dispatch_authorization_id"] for item in found["items"]]


def refused(reason):
    return {"status": "conflict", "reason": reason}


async def blocked_by(world, pid, *, waiting=1):
    """Until so many wait for ``pid``, or for one that waits for it."""
    for _ in range(100):
        if waiting <= await world.admin.fetchval(
            "WITH RECURSIVE w(pid) AS (SELECT $1::int UNION SELECT a.pid FROM pg_stat_activity a, w"
            " WHERE a.datname = current_database() AND w.pid = ANY(pg_blocking_pids(a.pid)))"
            " SELECT count(*) - 1 FROM w",
            pid,
        ):
            return
        await asyncio.sleep(0.05)
    pytest.fail("nothing waited for the open transaction")


async def test_the_plan_says_what_its_run_rests_on_and_nothing_else_of_the_source(
    world,
):
    """The platform compares these with its records before each opening; a missing one is None."""
    ordinary = await world.plan()
    assert (await world.state(ordinary))["automatic_run_source"] is None
    names = "irrigated_area_ha application_efficiency valve_id actuator_device_id"
    digests = "flow_evidence_digest soak_evidence_digest"
    assert set(RECHECKED_KEYS) == set(f"{names} {digests}".split())
    sealed = {key: f"signed {key}" for key in RECHECKED_KEYS if key != "soak_evidence_digest"}
    source = {**sealed, "water_truth": {"depletion_mm": 64}}
    run = await world.plan(field="f-2", device="act-2", value={SOURCE_KEY: source})
    said = (await world.state(run))["automatic_run_source"]
    assert said == {**sealed, "soak_evidence_digest": None}


async def test_a_run_opens_in_order_and_is_completed_once(world):
    run = await world.plan()
    assert (await world.state(run))["automatic_run"] is None
    assert await world.ask(run, 2) == refused("automatic_run_not_started")
    asked = []
    for number in range(1, COUNT + 1):
        answer = await world.ask(run, number)
        assert answer["status"] == "ok" and answer["replay"] is False, answer
        assert (await world.ask(run, number))["replay"] is True
        asked.append(answer["execution_request_id"])
        assert await world.end(run, "completed") == refused("automatic_run_not_complete")
        await world.delivered(answer)
    assert await world.ask(run, COUNT + 1) == refused("automatic_run_opening_unknown")
    state = await world.state(run)
    # The dispatch the rest of the platform knows is the first opening.
    assert state["execution_request"]["execution_request_id"] == asked[0]
    said = state["automatic_run"]
    assert [o["execution_request_id"] for o in said["openings"]] == asked
    assert [o["run_opening"] for o in said["openings"]] == [1, 2, 3]
    assert said["openings"][0]["receipt"] == {
        "status": "accepted",
        "reason": "device_acked",
        "nothing_sent": False,
        "age_s": pytest.approx(0, abs=60),
    }
    assert (said["opening_count"], said["opening_duration_sec"], said["soak_sec"]) == (
        COUNT,
        DURATION,
        SOAK,
    )
    assert said["ended_at"] is None and await world.live() == [run.auth]
    first = await world.end(run, "completed")
    assert first["replay"] is False and first["automatic_run"]["end_reason"] == "completed"
    again = await world.end(run, "emergency_stop")
    assert again["replay"] is True and again["automatic_run"]["end_reason"] == "completed"
    assert await world.live() == []
    events = await world.admin.fetch(
        "SELECT payload FROM decision_outbox_events WHERE event_type=$1",
        "AUTOMATIC_IRRIGATION_RUN_ENDED",
    )
    assert [json.loads(e["payload"])["end_reason"] for e in events] == ["completed"]


@pytest.fixture
def live_authority(monkeypatch):
    import live_claim

    monkeypatch.setenv("SAHOOL_FARM_SCOPE_ENFORCE", "true")
    monkeypatch.setenv("SAHOOL_SPECIALTY_ENFORCE", "true")
    monkeypatch.setenv("DECISION_CLAIM_PLATFORM_URL", "http://platform.invalid")
    authority = SimpleNamespace(allowed=True, checks=[])

    async def verify(url, tenant, field, payload):
        assert (tenant, field) == (TENANT, "f-1")
        assert payload["reviewed_by"] == "11" and payload["authorized_by"] == "22"
        authority.checks.append((payload["request_id"], payload["requested_by"]))
        return authority.allowed and payload["requested_by"] == "33"

    monkeypatch.setattr(live_claim, "_query", verify)
    return authority


async def test_starter_is_revalidated_on_every_opening_and_replay(world, live_authority):
    run = await world.plan(reviewer="11", authorizer="22")
    first = await world.ask(run, 1, requester="33")
    await world.delivered(first)
    second = await world.ask(
        run, 2, requester="system-scheduler", deadline=datetime.now(UTC) + timedelta(seconds=900)
    )
    granted = await world.claim(second)
    assert granted["status"] == "ok" and 0 < granted["plan_window_remaining_s"] <= 900
    await world.delivered(second)
    third = await world.ask(run, 3, requester="system-scheduler")
    live_authority.allowed = False
    assert await world.claim(third) == refused("claim_authority_denied")
    live_authority.allowed = True
    claimed = await world.claim(third)
    assert claimed["status"] == "ok" and claimed["plan_window_remaining_s"] > 0
    live_authority.allowed = False
    replay = await world.claim(third)
    assert replay["delivery_attempt_id"] == claimed["delivery_attempt_id"]
    assert replay["plan_window_remaining_s"] == 0
    assert live_authority.checks == [
        (request["execution_request_id"], "33")
        for request in (first, second, second, third, third, third)
    ]
    assert (
        await world.admin.fetchval(
            "SELECT requested_by FROM decision_execution_requests WHERE execution_request_id=$1",
            second["execution_request_id"],
        )
        == "system-scheduler"
    )
    close = await world.ask(run, command="close", requester="system-scheduler")
    assert (await world.claim(close))["status"] == "ok"
    assert len(live_authority.checks) == 6


async def test_a_later_opening_is_asked_by_the_starter_or_the_scheduler_only(world, live_authority):
    run = await world.plan(reviewer="11", authorizer="22")
    await world.delivered(await world.ask(run, 1, requester="33"))
    asked = len(live_authority.checks)
    second = await world.ask(run, 2, requester="44")
    assert await world.claim(second) == refused("claim_authority_denied")
    # Refused before the platform is asked: the grant of the starter does not cover someone else.
    assert len(live_authority.checks) == asked


@pytest.mark.parametrize(
    "changed",
    [
        "UPDATE decision_reviews SET action='reject', new_state='rejected' WHERE decision_id=$1",
        "UPDATE decision_record SET review_state='rejected' WHERE decision_id=$1",
        "UPDATE decision_record SET decision_value_digest=repeat('b', 64) WHERE decision_id=$1",
        "UPDATE decision_reviews SET approved_decision_value_digest=repeat('b', 64)"
        " WHERE decision_id=$1",
        "UPDATE decision_execution_requests SET status='failed'"
        " WHERE decision_id=$1 AND run_opening=1",
        "UPDATE decision_automatic_irrigation_runs SET opening_count=1 WHERE decision_id=$1",
        "UPDATE decision_automatic_irrigation_runs SET ended_at=now(), end_reason='completed',"
        " ended_by='u-1' WHERE decision_id=$1",
        "UPDATE decision_automatic_irrigation_runs SET field_id='f-2' WHERE decision_id=$1",
        "UPDATE decision_execution_delivery_attempts SET receipt_status='failed'"
        " WHERE execution_request_id IN"
        " (SELECT execution_request_id FROM decision_execution_requests WHERE decision_id=$1)",
    ],
)
async def test_a_grant_rests_on_every_record_it_was_given_on(world, live_authority, changed):
    """Each read alone: other rules of the claim may refuse the same change before this one."""
    import live_claim

    run = await world.plan(reviewer="11", authorizer="22")
    await world.delivered(await world.ask(run, 1, requester="33"))
    second = await world.ask(run, 2, requester="33")
    request = await world.admin.fetchrow(
        "SELECT * FROM decision_execution_requests WHERE execution_request_id=$1",
        second["execution_request_id"],
    )
    source = {"field_id": "f-1", "decision_type": "irrigation", "decision_value": {}}

    async def ask():
        return await live_claim.refusal(world.admin, request, source, production=True)

    assert await ask() is None
    asked = len(live_authority.checks)
    async with world.admin.transaction():
        await world.admin.execute("SET LOCAL session_replication_role = replica")
        assert await world.admin.execute(changed, run.decision) != "UPDATE 0"
        assert await ask() == "claim_authority_denied"
    assert len(live_authority.checks) == asked


async def test_scheduler_cannot_start_a_run_or_extend_a_deadline(world, live_authority):
    unstarted = await world.plan(reviewer="11", authorizer="22", device="other", field="other")
    opening = await world.ask(unstarted, 1, requester="system-scheduler")
    assert await world.claim(opening) == refused("claim_authority_denied")
    assert not live_authority.checks
    run = await world.plan(reviewer="11", authorizer="22")
    await world.delivered(await world.ask(run, 1, requester="33"))
    expired = datetime.now(UTC) - timedelta(seconds=1)
    second = await world.ask(run, 2, requester="system-scheduler", deadline=expired)
    assert await world.claim(second) == refused("advice_older_than_farm_limit")
    close = await world.ask(run, command="close", requester="system-scheduler", deadline=expired)
    assert (await world.claim(close))["status"] == "ok"
    assert len(live_authority.checks) == 1


async def test_the_next_opening_waits_for_the_one_before_it_and_for_its_soak(world):
    run = await world.plan()
    first = await world.ask(run, 1)
    assert await world.ask(run, 3) == refused("automatic_run_opening_out_of_order")
    assert await world.ask(run, 2) == refused("automatic_run_opening_before_not_confirmed")
    await world.claim(first)
    assert await world.ask(run, 2) == refused("automatic_run_opening_before_not_confirmed")
    await world.delivered(first, ago=DURATION + SOAK - 30)
    assert await world.ask(run, 2) == refused("automatic_run_soak_not_over")
    await world.claimed(first, DURATION + SOAK + 1)
    second = await world.ask(run, 2)
    assert second["status"] == "ok"
    await world.delivered(second, status="failed")
    assert await world.ask(run, 3) == refused("automatic_run_opening_before_not_confirmed")


async def test_an_ended_run_never_opens_again(world):
    run = await world.plan()
    await world.delivered(await world.ask(run, 1))
    second = await world.ask(run, 2)
    assert (await world.end(run))["automatic_run"]["end_reason"] == "emergency_stop"
    # Asked for before the end and not handed out yet: it is not handed out any more.
    assert await world.claim(second) == refused("automatic_run_ended")
    for number in (1, 3):
        assert await world.ask(run, number, key=uuid4().hex) == refused("automatic_run_ended")
    # Its valve may still be closed under the same authorization, after an opening too.
    closing = await world.ask(run, command="close")
    assert closing["status"] == "ok" and (await world.claim(closing))["status"] == "ok"


async def test_each_opening_on_advice_asks_for_its_field_again(world, monkeypatch):
    """An opening already asked for is told so; it answers for itself and not for the next one."""
    owner, advice = Ed25519PrivateKey.generate(), str(uuid4())
    monkeypatch.setenv("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY", owner.private_bytes_raw().hex())
    monkeypatch.setenv(
        "ADVICE_RECEIPT_VERIFY_PUBLIC_KEY", owner.public_key().public_bytes_raw().hex()
    )
    stamp = receipts.signed_stamp(
        event_id=advice,
        tenant_id=TENANT,
        field_id="f-1",
        payload_hash="a" * 64,
        occurred_at=datetime.now(UTC).isoformat(),
        advisory_validation_status="verified",
    )
    cites = {"advice_receipt_id": advice, "advice_audit_receipt": stamp}
    cites = receipts.seal_body({"decision_value": cites}, "decision_value")["decision_value"]
    run = await world.plan(value=cites)
    for number in (1, 2, 3):
        asked = await world.ask(run, number)
        assert asked.get("reason") == receipts.FIELD_UNCHECKED, (number, asked)
        question = asked["question"]
        assert (question["receipt_id"], question["field_id"]) == (advice, "f-1")
        assert {"operation_type": "irrigation"} in question["operations"]
        await world.delivered(await world.ask(run, number, word=advice))
        again = await world.ask(run, number, key=uuid4().hex)
        assert again["status"] == "conflict" and "question" not in again, again


async def test_a_run_is_not_ended_at_an_opening_it_has_left_behind(world):
    """Two passes of the runner overlap: the slow one knows nothing of the opening asked since."""
    run = await world.plan()
    await world.delivered(await world.ask(run, 1))
    assert (await world.ask(run, 2))["status"] == "ok"
    assert await world.end(run, last=1) == refused("automatic_run_has_moved_on")
    assert (await world.state(run))["automatic_run"]["ended_at"] is None
    ended = await world.end(run, last=2)
    assert (ended["status"], ended["replay"]) == ("ok", False)
    assert (await world.end(run, last=1))["replay"] is True, "ended is ended"


async def test_an_opening_claimed_before_the_run_ended_is_answered_with_no_time_left(
    world,
):
    """Refusing the replay would leave it in delivery for ever, and its water held with it."""
    run = await world.plan()
    opening = await world.ask(run, 1)
    assert (await world.claim(opening))["plan_window_remaining_s"] > 0
    assert (await world.claim(opening))["plan_window_remaining_s"] > 0
    await world.end(run)
    again = await world.claim(opening)
    assert (again["status"], again["replay"]) == ("ok", True)
    assert again["plan_window_remaining_s"] == 0


async def test_a_close_asked_for_during_the_run_stops_the_next_opening(world):
    run = await world.plan()
    await world.delivered(await world.ask(run, 1))
    assert (await world.ask(run, command="close"))["status"] == "ok"
    assert await world.ask(run, 2) == refused("automatic_run_was_closed")


async def test_a_close_alone_is_not_the_dispatch_of_the_run(world):
    """The platform reserves the well's water only while no opening was asked for."""
    run = await world.plan()
    assert (await world.ask(run, command="close"))["status"] == "ok"
    state = await world.state(run)
    assert state["execution_request"] is None and state["automatic_run"] is None


async def test_no_run_starts_once_its_only_close_was_used(world):
    """An authorization has room for one CLOSE: a run begun after it could not be stopped by one."""
    run, other = await world.plan(), await world.plan(field="f-2", device="act-2")
    assert (await world.ask(run, command="close"))["status"] == "ok"
    assert await world.ask(run, 1) == refused("automatic_run_was_closed")
    assert (await world.state(run))["automatic_run"] is None and await world.live() == []
    assert (await world.ask(other, 1))["status"] == "ok", "another valve's CLOSE stops nothing"


async def _write_close(conn, plan, device):
    """The row of a CLOSE under ``plan``'s authorization, with the time its transaction began."""
    await conn.execute(
        "INSERT INTO decision_execution_requests(execution_request_id,tenant_id,"
        "dispatch_authorization_id,execution_plan_id,decision_id,target_type,target_id,"
        "operation_type,command_payload,status,idempotency_key,request_hash,requested_by)"
        " VALUES($1,$2::uuid,$3,$4,$5,'equipment',$6,'irrigation',$7::jsonb,'queued',$1,$1,'u')",
        f"c-{uuid4().hex}",
        TENANT,
        plan.auth,
        plan.plan,
        plan.decision,
        device,
        json.dumps({"command": "close", "payload": {}}),
    )


@pytest.mark.parametrize("reached", ["asked", "claimed", "delivered"])
async def test_the_runs_only_close_begun_just_before_it_started_stops_the_whole_run(
    world, database, reached
):
    """The run starts first and the CLOSE carries the earlier time. It is the only one there is."""
    run = await world.plan()
    closing = await database.app_connection()
    try:
        async with closing.transaction():
            await closing.execute("SELECT set_config('app.current_tenant', $1, true)", TENANT)
            first = await world.ask(run, 1)
            assert first["status"] == "ok"
            if reached == "claimed":
                assert (await world.claim(first))["plan_window_remaining_s"] > 0
            elif reached == "delivered":
                await world.delivered(first)
            await _write_close(closing, run, run.device)
    finally:
        await closing.close()
    if reached == "asked":
        assert await world.claim(first) == refused("automatic_run_was_closed")
    elif reached == "claimed":
        answer = await world.claim(first)
        assert (answer["status"], answer["plan_window_remaining_s"]) == ("ok", 0)
    else:
        assert await world.ask(run, 2) == refused("automatic_run_was_closed")


@pytest.mark.parametrize("claimed", [False, True])
async def test_a_close_written_while_an_opening_was_admitted_still_stops_it(
    world, database, claimed
):
    """It has the earlier time and was not visible yet: the opening itself does not follow it."""
    other = await world.plan(operation="irrigation")
    run = await world.plan()
    await world.delivered(await world.ask(run, 1))
    closing = await database.app_connection()
    try:
        async with closing.transaction():
            await closing.execute("SELECT set_config('app.current_tenant', $1, true)", TENANT)
            await _write_close(closing, other, run.device)
            second = await world.ask(run, 2)
            assert second["status"] == "ok"
            if claimed:
                assert (await world.claim(second))["plan_window_remaining_s"] > 0
    finally:
        await closing.close()
    answer = await world.claim(second)
    if claimed:
        assert (answer["status"], answer["plan_window_remaining_s"]) == ("ok", 0)
    else:
        assert answer == refused("automatic_run_was_closed")


@pytest.mark.parametrize("same", [{"field": "f-1"}, {"device": "act-1"}])
async def test_one_live_run_per_field_and_per_valve_controller(world, same):
    first = await world.plan()
    second = await world.plan(**{"field": "f-2", "device": "act-2", **same})
    apart = await world.plan(field="f-3", device="act-3")
    if "field" in same:  # started before the other was approved
        await world.admin.execute("SET session_replication_role = replica")
        await world.admin.execute(
            "UPDATE decision_reviews SET reviewed_at = (SELECT reviewed_at FROM decision_reviews"
            " WHERE decision_id = $2) WHERE decision_id = $1",
            first.decision,
            second.decision,
        )
        await world.admin.execute("SET session_replication_role = origin")
    assert (await world.ask(first, 1))["status"] == "ok"
    assert await world.ask(second, 1) == refused("another_automatic_run_is_live")
    assert (await world.ask(apart, 1))["status"] == "ok"
    await world.end(first)
    assert (await world.ask(second, 1))["status"] == "ok"


async def test_two_callers_of_the_same_opening_get_one(world):
    run = await world.plan()
    answers = await asyncio.gather(
        *(world.ask(run, 1, key=f"caller-{n}") for n in range(4)),
        return_exceptions=True,
    )
    assert sorted(a["status"] for a in answers) == ["conflict"] * 3 + ["ok"], answers
    assert {a.get("reason") for a in answers} == {
        None,
        "automatic_run_opening_already_requested",
    }
    assert (await world.state(run))["automatic_run"]["openings"][0]["run_opening"] == 1


async def test_the_same_request_sent_twice_at_once_gets_the_first_ones_answer(world, database):
    """The second one looked before the first was committed, then waited for the authorization."""
    run = await world.plan()
    holder = await database.app_connection()
    try:
        async with holder.transaction():
            await holder.execute("SELECT set_config('app.current_tenant', $1, true)", TENANT)
            await holder.execute(
                "SELECT 1 FROM decision_dispatch_authorizations"
                " WHERE dispatch_authorization_id = $1 FOR UPDATE",
                run.auth,
            )
            pid = await holder.fetchval("SELECT pg_backend_pid()")
            both = [asyncio.create_task(world.ask(run, 1)) for _ in range(2)]
            await blocked_by(world, pid, waiting=2)
        answers = await asyncio.gather(*both)
    finally:
        await holder.close()
    assert [a["status"] for a in answers] == ["ok", "ok"], answers
    assert sorted(a["replay"] for a in answers) == [False, True]
    assert len({a["execution_request_id"] for a in answers}) == 1


@pytest.mark.parametrize(
    "said",
    [
        {"run_opening": 0},
        {"run_opening": True},
        {"run_opening": "1"},
        {"run_opening": None},
        {"run_opening": COUNT + 1},
        {"run_opening": 1, "outer": {"run_opening": 2}},
    ],
)
async def test_an_opening_names_its_number(world, said):
    run = await world.plan()
    assert await world.ask(run, **said) == refused("automatic_run_opening_unknown")


async def test_an_opening_is_as_long_as_was_signed(world):
    run = await world.plan()
    for seconds in (DURATION - 1, DURATION + 1):
        assert await world.ask(run, 1, duration_sec=seconds) == refused(
            "automatic_run_opening_duration_mismatch"
        )
    assert await world.live() == []


@pytest.mark.parametrize("off", [FLAG, RUNNER_FLAG])
async def test_switched_off_nothing_opens_and_a_run_can_still_be_closed_and_ended(
    world, monkeypatch, off
):
    run = await world.plan()
    waiting = await world.ask(run, 1)
    monkeypatch.delenv(off)
    assert await world.claim(waiting) == refused("automatic_run_has_no_runner")
    assert await world.ask(run, 2) == refused("automatic_run_has_no_runner")
    assert (await world.ask(run, command="close"))["status"] == "ok"
    assert (await world.end(run))["status"] == "ok"


async def test_an_approval_that_no_longer_stands_is_not_handed_out(world):
    run = await world.plan()
    waiting = await world.ask(run, 1)
    async with world.admin.transaction():
        await world.admin.execute("SET LOCAL session_replication_role = replica")
        await world.admin.execute(
            "UPDATE decision_record SET review_state='rejected' WHERE decision_id=$1",
            run.decision,
        )
    assert await world.claim(waiting) == refused("authorization_not_executable")


async def decided_again(conn, *, field="f-1", tenant=TENANT, kind="irrigation", state="approved"):
    """Another decision of the field, reviewed now."""
    tag = f"n-{uuid4().hex}"
    await conn.execute(
        "INSERT INTO decision_record(decision_id,tenant_id,decision_type,stage,field_id,"
        "decision_value,review_state,candidate_lineage_id)"
        " VALUES($1,$2::uuid,$3,'candidate',$4,'{}',$5,$1)",
        tag,
        tenant,
        kind,
        field,
        state,
    )
    if state != "pending_approval":
        await conn.execute(
            "INSERT INTO decision_reviews(review_id,decision_id,tenant_id,action,previous_state,"
            "new_state,reason,reviewed_by,candidate_lineage_id,idempotency_key,request_hash,"
            "policy_version) VALUES($1,$1,$2::uuid,$3,'pending_approval',$4,'ok','r',$1,$1,$1,"
            "'p1')",
            tag,
            tenant,
            "approve" if state == "approved" else "reject",
            state,
        )
    return tag


NEWER = "newer_decision_for_field"


async def test_a_newer_decision_for_the_field_stops_every_later_step_of_the_run(world):
    """Not started, waiting to be handed out, or waiting for the next opening."""
    unstarted = await world.plan()
    waiting = await world.plan(device="act-2")
    opened = await world.plan(device="act-3")
    last = opened  # the newest of the three: none of them replaces it
    first = await world.ask(last, 1)
    await world.delivered(first)
    assert (await world.state(last))["newer_decision_id"] is None
    # The two older runs of the field were already replaced by it.
    assert await world.ask(unstarted, 1) == refused(NEWER)
    assert await world.ask(waiting, 1) == refused(NEWER)
    assert (await world.state(unstarted))["newer_decision_id"] is None, "said of a started run"

    newer = await decided_again(world.admin, kind="irrigation_mpc")
    assert await world.ask(last, 2) == refused(NEWER)
    assert (await world.state(last))["newer_decision_id"] == newer
    closing = await world.ask(last, None, "close")
    assert closing["status"] == "ok", "a valve can always be closed"
    assert (await world.claim(closing))["status"] == "ok"


async def test_a_decision_is_as_new_as_its_approval(world):
    """Proposed before this run's decision, and approved after it."""
    run = await world.plan()
    waiting = await world.ask(run, 1)
    late = await decided_again(world.admin)
    async with world.admin.transaction():
        await world.admin.execute("SET LOCAL session_replication_role = replica")
        await world.admin.execute(
            "UPDATE decision_record SET created_at = now() - interval '9 days' WHERE decision_id=$1",
            late,
        )
    assert (await world.state(run))["newer_decision_id"] == late
    assert await world.claim(waiting) == refused(NEWER)


async def test_how_far_another_run_got_does_not_keep_this_one_live(world):
    run, other = await world.plan(), await world.plan(field="f-2", device="act-2")
    for number in (1, 2):
        await world.delivered(await world.ask(other, number))
    assert (await world.ask(run, 1))["status"] == "ok"
    assert (await world.end(run, last=1))["status"] == "ok"
    assert await world.live() == [other.auth]


async def test_an_opening_that_waits_is_not_handed_out_after_a_newer_decision(world):
    run = await world.plan()
    waiting = await world.ask(run, 1)
    await decided_again(world.admin)
    assert await world.claim(waiting) == refused(NEWER)


async def test_what_is_not_a_newer_decision_of_the_field_changes_nothing(world):
    old = await decided_again(world.admin)
    run = await world.plan()
    waiting = await world.ask(run, 1)
    for other in (
        {"state": "pending_approval"},
        {"state": "rejected"},
        {"field": "f-2"},
        {"tenant": OTHER},
        {"kind": "fertilization"},
    ):
        await decided_again(world.admin, **other)
    # Approved after this one, and taken back since: it stands for nothing.
    withdrawn = await decided_again(world.admin)
    async with world.admin.transaction():
        await world.admin.execute("SET LOCAL session_replication_role = replica")
        await world.admin.execute(
            "UPDATE decision_record SET review_state='rejected' WHERE decision_id=$1",
            withdrawn,
        )
    assert old and (await world.state(run))["newer_decision_id"] is None
    assert (await world.claim(waiting))["status"] == "ok"


async def test_a_person_waters_by_hand_under_an_older_decision(world):
    """The rule is about a run nobody watches; a person's own irrigation is theirs to judge."""
    by_hand = await world.plan(operation="irrigation")
    before = await world.state(by_hand)
    await decided_again(world.admin)
    after = await world.state(by_hand)
    assert after == before and after["newer_decision_id"] is None


async def test_two_endings_at_once_keep_the_first(world, database):
    run = await world.plan()
    assert (await world.ask(run, 1))["status"] == "ok"
    first = await database.app_connection()
    try:
        async with first.transaction():
            await first.execute("SELECT set_config('app.current_tenant', $1, true)", TENANT)
            await first.execute(
                "UPDATE decision_automatic_irrigation_runs SET ended_at=now(),"
                " end_reason='close_unconfirmed', ended_by='u' WHERE dispatch_authorization_id=$1",
                run.auth,
            )
            pid = await first.fetchval("SELECT pg_backend_pid()")
            second = asyncio.create_task(world.end(run))
            await blocked_by(world, pid)
        answer = await second
    finally:
        await first.close()
    assert answer["replay"] is True
    assert answer["automatic_run"]["end_reason"] == "close_unconfirmed"
    # The platform settles the run's water on this answer, so the plan must say it too.
    assert (await world.state(run))["automatic_run"]["ended_at"] is not None


async def test_an_ending_waits_for_a_claim_under_way(world, database):
    """The two never cross: the ending is recorded after the claim, or the claim sees it."""
    run = await world.plan()
    waiting = await world.ask(run, 1)
    ending = await database.app_connection()
    try:
        async with ending.transaction():
            await ending.execute("SELECT set_config('app.current_tenant', $1, true)", TENANT)
            await ending.execute(
                "UPDATE decision_automatic_irrigation_runs SET ended_at=now(),"
                " end_reason='emergency_stop', ended_by='u' WHERE dispatch_authorization_id=$1",
                run.auth,
            )
            pid = await ending.fetchval("SELECT pg_backend_pid()")
            claim = asyncio.create_task(world.claim(waiting))
            await blocked_by(world, pid)
            assert not claim.done()
        assert await claim == refused("automatic_run_ended")
    finally:
        await ending.close()


async def test_another_tenant_sees_and_ends_nothing(world):
    run = await world.plan()
    assert (await world.ask(run, 1))["status"] == "ok"
    assert await world.live(tenant=OTHER) == []
    assert (await world.end(run, tenant=OTHER))["status"] == "not_found"
    assert (await world.ask(run, 2, tenant=OTHER))["status"] == "not_found"
    assert await world.live() == [run.auth]


async def test_a_number_belongs_to_a_sealed_run_only(world):
    run = await world.plan(operation="irrigation")
    assert await world.ask(run, 1) == refused("operation_type_mismatch")
    violation = persistence._execution_request_plan_violation(
        {"plan_operation_type": "irrigation", "planned_end": None},
        SimpleNamespace(
            operation_type="irrigation",
            target_type="equipment",
            command_payload={"command": "open", "payload": {"run_opening": 1}},
        ),
        now=persistence.datetime.now(persistence.UTC),
    )
    assert violation == "run_opening_needs_an_automatic_run"


async def test_what_a_run_was_and_how_it_ended_cannot_be_rewritten(world, database):
    run = await world.plan()
    request = await world.ask(run, 1)
    await world.end(run)
    for statement, key in (
        ("UPDATE decision_automatic_irrigation_runs SET ended_at=NULL, end_reason=NULL,"
         " ended_by=NULL WHERE dispatch_authorization_id=$1", run.auth),
        ("UPDATE decision_automatic_irrigation_runs SET end_reason='completed'"
         " WHERE dispatch_authorization_id=$1", run.auth),
        ("DELETE FROM decision_automatic_irrigation_runs WHERE dispatch_authorization_id=$1",
         run.auth),
        ("UPDATE decision_execution_requests SET run_opening=2 WHERE execution_request_id=$1",
         request["execution_request_id"]),
    ):  # fmt: skip
        with pytest.raises(asyncpg.RaiseError):
            await database.admin.execute(statement, key)
    live = await world.plan(field="f-9", device="act-9")
    await world.ask(live, 1)
    for change in ("opening_count=9", "field_id='x'", "started_at=now()"):
        with pytest.raises(asyncpg.RaiseError):
            await database.admin.execute(
                f"UPDATE decision_automatic_irrigation_runs SET {change}"
                " WHERE dispatch_authorization_id=$1",
                live.auth,
            )


async def test_041_can_be_applied_again_and_hands_on_the_runtime_roles_rights(world, database):
    sql = next(m.sql for m in runner.load_migrations() if m.version.startswith("041_"))
    await database.admin.execute(sql)
    rights = await database.admin.fetch(
        "SELECT privilege_type FROM information_schema.role_table_grants"
        " WHERE table_name='decision_automatic_irrigation_runs' AND grantee=$1",
        database.role,
    )
    assert {row[0] for row in rights} == {"SELECT", "INSERT", "UPDATE"}


async def test_a_close_is_not_an_opening_of_the_run(world):
    """Two of three openings and an accepted CLOSE are not a complete run of three."""
    run = await world.plan()
    for number in (1, 2):
        await world.delivered(await world.ask(run, number))
    closing = await world.ask(run, command="close")
    await world.delivered(closing)
    openings = (await world.state(run))["automatic_run"]["openings"]
    assert [o["run_opening"] for o in openings] == [1, 2]
    assert closing["execution_request_id"] not in {o["execution_request_id"] for o in openings}
    assert await world.end(run, "completed") == refused("automatic_run_not_complete")


async def test_a_close_of_an_earlier_day_does_not_stop_todays_run(world):
    earlier, today = await world.plan(field="f-9"), await world.plan()
    closing = await world.ask(earlier, command="close")
    async with world.admin.transaction():
        await world.admin.execute("SET LOCAL session_replication_role = replica")
        await world.admin.execute(
            "UPDATE decision_execution_requests SET requested_at = now() - interval '1 day'"
            " WHERE execution_request_id = $1",
            closing["execution_request_id"],
        )
    await world.delivered(await world.ask(today, 1))
    assert (await world.ask(today, 2))["status"] == "ok"


async def test_the_live_runs_are_told_oldest_first(world):
    runs = [await world.plan(field=f"f-{n}", device=f"act-{n}") for n in (1, 2, 3)]
    for run, hours in zip(runs, (2, 3, 1), strict=True):
        assert (await world.ask(run, 1))["status"] == "ok"
        async with world.admin.transaction():
            await world.admin.execute("SET LOCAL session_replication_role = replica")
            await world.admin.execute(
                "UPDATE decision_automatic_irrigation_runs"
                " SET started_at = now() - $2 * interval '1 hour'"
                " WHERE dispatch_authorization_id = $1",
                run.auth,
                float(hours),
            )
    assert await world.live() == [runs[1].auth, runs[0].auth, runs[2].auth]


async def test_the_table_too_has_room_for_one_request_without_a_number(world):
    """An ordinary plan's only request, or the one CLOSE of a run."""
    plan = await world.plan(operation="irrigation")
    await _write_close(world.admin, plan, plan.device)
    with pytest.raises(asyncpg.UniqueViolationError):
        await _write_close(world.admin, plan, plan.device)


# ── a day of the water ledger waters its field once ─────────────────────────────────────────
async def proposal(
    world,
    *,
    deficit=22.13,
    day="2026-12-26",
    field="f-1",
    depth_limits=None,
    operation="irrigation",
    zones=(),
):
    """What the platform's daily bridge proposes from one ledger row, approved and authorized."""
    version = ledger_versions.ledger_version(
        tenant_id=TENANT,
        field_id=field,
        ledger_date=day,
        applied_water_status="recorded",
        row={
            "depletion_mm": 40.0 + deficit,
            "deficit_mm": deficit,
            "taw_mm": 120.0,
            "raw_mm": 40.0,
        },
    )
    value = {
        "source_type": ledger_versions.SOURCE_TYPE,
        "ledger_date": day,
        ledger_versions.KEY: version,
    }
    plan = await world.plan(
        field=field,
        device=f"valve-{field}",
        operation=operation,
        value=value,
        depth_limits=depth_limits,
        zones=zones,
    )
    plan.word = version["digest"]
    return plan


async def ask_for(plan, command="open", *, word=True, target="equipment", key="x"):
    said = {"device_id": plan.device, "field_id": plan.field}
    if command == "open":
        said["duration_sec"] = DURATION
    return await persistence.create_execution_request(
        tenant_id=TENANT,
        dispatch_authorization_id=plan.auth,
        requested_by="operator",
        payload=SimpleNamespace(
            execution_plan_id=plan.plan,
            decision_id=plan.decision,
            target_type=target,
            target_id=plan.device,
            operation_type="irrigation",
            command_payload={"command": command, "payload": said},
            idempotency_key=f"{plan.auth}:{command}:{key}",
        ),
        ledger_version=plan.word if word else None,
    )


async def day_of(world, plan):
    return (await world.state(plan))["ledger_day"]


async def test_only_the_newest_proposal_of_a_ledger_day_is_requested(world):
    """The balance went up and came back: the first proposal holds the figures of the third."""
    old = await proposal(world)
    assert await day_of(world, old) == {"newer_decision_id": None, "requested_decision_id": None}
    # Another day, another field and a decision of another kind say nothing about this one.
    await proposal(world, day="2026-12-27")
    await proposal(world, field="f-2")
    ordinary = await world.plan(operation="irrigation", value={"ledger_date": "2026-12-26"})
    assert await day_of(world, ordinary) is None
    assert (await day_of(world, old))["newer_decision_id"] is None
    middle, new = await proposal(world, deficit=25.13), await proposal(world)
    assert new.word == old.word
    for plan in (old, middle):
        assert (await day_of(world, plan))["newer_decision_id"] == new.decision
        assert await ask_for(plan) == refused("water_ledger_proposal_superseded")
    # Its valve may still be closed, and that waters nothing.
    assert (await ask_for(old, "close"))["status"] == "ok"
    assert (await ask_for(new))["status"] == "ok"
    assert (await ask_for(new))["replay"] is True


async def test_a_rejected_newest_proposal_still_stops_the_older_ones(world):
    """A person said no to the day's newest figure; an older figure is not the way around it."""
    old, new = await proposal(world), await proposal(world, deficit=25.13)
    await world.admin.execute(
        "UPDATE decision_record SET review_state = 'rejected' WHERE decision_id = $1", new.decision
    )
    assert (await day_of(world, old))["newer_decision_id"] == new.decision
    assert await ask_for(old) == refused("water_ledger_proposal_superseded")


async def test_of_two_proposals_of_one_instant_one_is_the_newest(world):
    one, two = await proposal(world), await proposal(world)
    await world.admin.execute(
        "UPDATE decision_record SET created_at = now() WHERE decision_id = ANY($1::text[])",
        [one.decision, two.decision],
    )
    last, first = sorted((one, two), key=lambda plan: plan.decision, reverse=True)
    assert (await day_of(world, last))["newer_decision_id"] is None
    assert (await day_of(world, first))["newer_decision_id"] == last.decision
    assert await ask_for(first) == refused("water_ledger_proposal_superseded")
    assert (await ask_for(last))["status"] == "ok"


async def test_a_proposal_made_before_versions_were_kept_is_one_of_its_day(world):
    """It names its day beside the version it does not have."""
    kept = await proposal(world)
    before = await world.plan(
        operation="irrigation",
        value={"source_type": ledger_versions.SOURCE_TYPE, "ledger_date": "2026-12-26"},
    )
    assert (await day_of(world, kept))["newer_decision_id"] == before.decision
    assert await ask_for(kept) == refused("water_ledger_proposal_superseded")


async def test_another_tenants_proposals_are_not_of_this_day(world):
    """Asked past the row security, which hides them as well."""
    own = await proposal(world)
    await world.admin.execute(
        "INSERT INTO decision_record(decision_id,tenant_id,decision_type,stage,field_id,"
        "decision_value,review_state,candidate_lineage_id) SELECT 'd-other',$2::uuid,"
        "decision_type,stage,field_id,decision_value,review_state,'d-other'"
        " FROM decision_record WHERE decision_id = $1",
        own.decision,
        OTHER,
    )
    assert 2 == await world.admin.fetchval("SELECT count(*) FROM decision_record")
    day = await persistence._ledger_day(world.admin, tenant_id=TENANT, decision_id=own.decision)
    assert day == {"newer_decision_id": None, "requested_decision_id": None}


async def window_closes(world, plan, end):
    async with world.admin.transaction():
        await world.admin.execute("SET LOCAL session_replication_role = replica")
        await world.admin.execute(
            f"UPDATE decision_execution_plans SET planned_end = {end} WHERE execution_plan_id = $1",
            plan.plan,
        )


@pytest.mark.parametrize(
    "became", ["queued", "delivering", "accepted", "failed", "accepted_and_unsent"]
)
async def test_a_ledger_day_that_was_watered_is_not_watered_again(world, became):
    first = await proposal(world)
    request = await ask_for(first)
    if became == "delivering":  # in the actuator's hands, and it may open after the window too
        assert (await world.claim(request))["status"] == "ok"
        await window_closes(world, first, "now() - interval '2 minutes'")
    elif became == "accepted_and_unsent":  # the two contradict each other: it is taken as sent
        await receipt_of(world, request, "accepted")
    elif became != "queued":
        await world.delivered(request, status=became)  # failed, and nothing says it was not sent
    again = await proposal(world, deficit=18.0)
    assert await day_of(world, again) == {
        "newer_decision_id": None,
        "requested_decision_id": first.decision,
    }
    assert await ask_for(again) == refused("water_ledger_day_already_requested")


@pytest.mark.parametrize(
    "told", [{"command": "close"}, {}, {"command": "close", "zone_id": "North block"}]
)
async def test_a_person_sent_to_stop_waits_for_nothing_and_opens_no_day(world, told):
    """An older proposal of the day, no word of the platform and no depth: a stop asks for none."""
    zones = ["f-1", told["zone_id"]] if "zone_id" in told else []
    stop = await proposal(world, operation="stop_irrigation", depth_limits={}, zones=zones)
    new = await proposal(world)
    out = await persistence.create_execution_request(
        tenant_id=TENANT,
        dispatch_authorization_id=stop.auth,
        requested_by="operator",
        payload=SimpleNamespace(
            execution_plan_id=stop.plan,
            decision_id=stop.decision,
            target_type="task",
            target_id=stop.device,
            operation_type="stop_irrigation",
            command_payload={"field_id": stop.field, **told},
            idempotency_key="stop",
        ),
    )
    assert out["status"] == "ok", out
    assert (await day_of(world, new))["requested_decision_id"] is None
    assert (await ask_for(new))["status"] == "ok"


async def receipt_of(world, request, status):
    """The adapter's receipt, which says that it sent nothing."""
    assert (await world.claim(request))["status"] == "ok"
    out = await persistence.record_execution_receipt(
        tenant_id=TENANT,
        execution_request_id=request["execution_request_id"],
        adapter_id="actuator",
        delivery_token="t" * 32,
        receipt_id="r-unsent",
        receipt_status=status,
        receipt_payload={"reason": ledger_versions.NOT_CURRENT, "nothing_sent": True},
    )
    assert out["status"] == "ok", out


@pytest.mark.parametrize("end", ["now() - interval '30 seconds'", "NULL"])
async def test_a_request_that_may_still_be_handed_out_keeps_its_ledger_day(world, end):
    """Another instance's clock may be behind this one's, and a window without an end stays open."""
    first = await proposal(world)
    await ask_for(first)
    await window_closes(world, first, end)
    assert await ask_for(await proposal(world)) == refused("water_ledger_day_already_requested")


@pytest.mark.parametrize("proof", ["nothing_sent", "window_closed"])
async def test_a_request_that_sent_nothing_leaves_its_ledger_day_open(world, proof):
    first = await proposal(world)
    request = await ask_for(first)
    if proof == "nothing_sent":
        await receipt_of(world, request, "failed")
    else:  # nobody is handed a request after the window of its plan
        await window_closes(world, first, "now() - interval '2 minutes'")
        assert await world.claim(request) == refused("plan_expired")
    assert (await ask_for(await proposal(world)))["status"] == "ok"


@pytest.mark.parametrize("target", ["task", "equipment "])
async def test_only_a_valves_own_close_needs_no_word(world, target):
    """A person given a task reads its whole text, whatever its command is called."""
    plan = await proposal(world)
    assert await ask_for(plan, "close", word=False, target=target) == refused(
        "water_ledger_check_required"
    )
    assert (await ask_for(plan, "close", word=False))["status"] == "ok"


async def held_before_its_outbox(world, database, plan):
    """The request of ``plan``, written and not committed; and what lets it go on."""
    gate = await database.app_connection()
    hold = gate.transaction()
    await hold.start()
    await gate.execute("LOCK TABLE decision_outbox_events IN EXCLUSIVE MODE")
    asked = asyncio.create_task(ask_for(plan))
    await blocked_by(world, gate.get_server_pid())
    return gate, hold, asked


async def test_two_proposals_of_a_day_asked_for_at_once_water_it_once(world, database):
    """The first is asked for while it is the newest. The second is recorded, and asked for, before
    the first request can be seen: on two connections, one waits for the other."""
    first = await proposal(world)
    gate, hold, asked = await held_before_its_outbox(world, database, first)
    try:
        second = asyncio.create_task(ask_for(await proposal(world, deficit=25.13)))
        await blocked_by(world, gate.get_server_pid(), waiting=2)
    finally:
        await hold.rollback()
        await gate.close()
    assert (await asked)["status"] == "ok"
    assert await second == refused("water_ledger_day_already_requested")
    assert 1 == await world.admin.fetchval("SELECT count(*) FROM decision_execution_requests")


async def test_a_retry_without_the_word_learns_of_the_request_it_waited_for(world, database):
    plan = await proposal(world)
    gate, hold, asked = await held_before_its_outbox(world, database, plan)
    try:
        retry = asyncio.create_task(ask_for(plan, word=False))
        await blocked_by(world, gate.get_server_pid(), waiting=2)
    finally:
        await hold.rollback()
        await gate.close()
    assert (await asked)["replay"] is False
    assert (await retry)["replay"] is True


@pytest.mark.parametrize(
    ("limits", "reason"),
    [
        ({}, ledger_versions.PLAN_DEPTH_UNPROVEN),
        ({"max_irrigation_mm": 40}, ledger_versions.PLAN_DEPTH_EXCEEDS_DEFICIT),
    ],
)
async def test_legacy_ledger_plan_cannot_open_over_missing_or_excessive_depth(
    world, limits, reason
):
    plan = await proposal(world, depth_limits=limits)
    assert await ask_for(plan) == refused(reason)
    assert not await world.admin.fetchval(
        "SELECT EXISTS(SELECT 1 FROM decision_execution_requests WHERE decision_id=$1)",
        plan.decision,
    )
    assert (await ask_for(plan, "close", word=False))["status"] == "ok"
