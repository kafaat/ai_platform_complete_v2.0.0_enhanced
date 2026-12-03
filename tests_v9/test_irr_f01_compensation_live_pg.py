"""Atomic, tenant-scoped compensation on the migrated schema and restricted request role."""

import asyncio
import json
from uuid import UUID, uuid4

import pytest

from tests_v9.test_irr_f01_reservation_live_pg import APP_DSN, END, START, _adapter, _req
from tests_v9.test_irr_f01_reservation_live_pg import live as live

pytestmark = pytest.mark.integration


class RecordingPort:
    def __init__(self):
        self.calls = []

    async def mark_dispatch_failed(self, conn, *, execution_request_ref, reason):
        self.calls.append((execution_request_ref, reason))


async def reserve(live, nodes=("n1", "n2")):
    adapter, kernel = _adapter()
    from api.irrigation_execution_request_port import EmitEventExecutionRequestPort

    conn = live["app"]
    port = EmitEventExecutionRequestPort()
    async with conn.transaction():
        outcome = await adapter.reserve_and_request_dispatch_db(
            conn,
            tenant_id=live["tenant"],
            project_id=live["project"],
            requested_start=START,
            requested_end=END,
            resources=[_req(kernel, live[node], "shared_capacity", "1", "10") for node in nodes],
            execution_ref_type="manual_execution",
            execution_ref_id=str(uuid4()),
            calculation_model_version="v1",
            execution_port=port,
            correlation_id=uuid4(),
        )
    await conn.execute("SELECT set_config('app.current_tenant', $1, false)", str(live["tenant"]))
    return dict(
        tenant_id=live["tenant"],
        reservation_ids=outcome.reservation_ids,
        execution_request_ref=outcome.dispatch_intent_id,
        execution_port=port,
        reason="device refused",
    )


async def snapshot(live):
    conn = live["app"]
    await conn.execute("SELECT set_config('app.current_tenant', $1, false)", str(live["tenant"]))
    states = await conn.fetch(
        "SELECT state FROM irrigation_resource_reservations ORDER BY reservation_id"
    )
    events = await conn.fetchval(
        "SELECT count(*) FROM irrigation_resource_reservation_events WHERE event_type='cancelled'"
    )
    failures = await conn.fetchval(
        "SELECT count(*) FROM events WHERE tenant_id=$1 AND event_type='irrigation.reservation.dispatch_failed'",
        live["tenant"],
    )
    return [row["state"] for row in states], events, failures


async def test_empty_and_duplicate_compensation_sets_are_refused_before_the_port(live):
    compensate = _adapter()[0].compensate_dispatch_failure
    args = await reserve(live)
    port = RecordingPort()
    rid = args["reservation_ids"][0]
    for ids, code in [
        ([], "COMPENSATION_RESERVATIONS_REQUIRED"),
        ([rid, rid], "COMPENSATION_DUPLICATE_RESERVATION"),
    ]:
        async with live["app"].transaction():
            with pytest.raises(ValueError, match=f"^{code}$"):
                await compensate(
                    live["app"], **{**args, "reservation_ids": ids, "execution_port": port}
                )
    assert not port.calls
    assert await snapshot(live) == (["reserved", "reserved"], 0, 0)


async def test_compensation_requires_an_active_caller_transaction(live):
    compensate = _adapter()[0].compensate_dispatch_failure
    args = await reserve(live)
    with pytest.raises(ValueError, match="^COMPENSATION_TRANSACTION_REQUIRED$"):
        await compensate(live["app"], **args)
    assert await snapshot(live) == (["reserved", "reserved"], 0, 0)


async def test_exact_compensation_replay_preserves_history_and_one_failure_event(live):
    compensate = _adapter()[0].compensate_dispatch_failure
    args = await reserve(live)
    conn = live["app"]
    async with conn.transaction():
        await compensate(conn, **args)
    async with conn.transaction():
        await compensate(conn, **{**args, "reservation_ids": args["reservation_ids"][::-1]})
    assert await snapshot(live) == (["cancelled", "cancelled"], 2, 1)
    for change in (
        {"reason": "different"},
        {"execution_request_ref": str(uuid4())},
        {"reservation_ids": args["reservation_ids"][:1]},
    ):
        async with conn.transaction():
            with pytest.raises(ValueError, match="^COMPENSATION_CONFLICT$"):
                await compensate(conn, **{**args, **change})
    assert await snapshot(live) == (["cancelled", "cancelled"], 2, 1)


@pytest.mark.parametrize("terminal", ["expired", "cancelled"])
async def test_terminal_or_historical_cancellation_is_preserved(live, terminal):
    compensate = _adapter()[0].compensate_dispatch_failure
    args = await reserve(live, ("n1",))
    conn = live["app"]
    reservation_id = UUID(args["reservation_ids"][0])
    # Seed history through the owner using the v195 schema: U1 ends at v196, before the
    # v205 transition helper. One statement keeps the terminal row and its event atomic,
    # with the restricted writer's grants unchanged.
    seeded_id = await live["admin"].fetchval(
        """WITH seeded AS (
            UPDATE irrigation_resource_reservations
            SET state = $3, released_at = NOW(), release_reason = $4
            WHERE tenant_id = $1 AND reservation_id = $2 AND state = 'reserved'
            RETURNING tenant_id, reservation_id, state, release_reason, correlation_id
        )
        INSERT INTO irrigation_resource_reservation_events (
            tenant_id, reservation_id, event_type, causation_id, correlation_id, payload
        )
        SELECT tenant_id, reservation_id, state, NULL,
               COALESCE(correlation_id, reservation_id),
               jsonb_build_object('from_state', NULL::text, 'to_state', state,
                                  'reason', release_reason)
        FROM seeded
        RETURNING reservation_id""",
        live["tenant"],
        reservation_id,
        terminal,
        "existing history",
    )
    assert seeded_id == reservation_id, "fixture must seed the requested terminal history"
    before = await snapshot(live)
    history = await _history(live, reservation_id)
    # Compensation itself runs as the restricted writer (live["app"]), never the owner.
    async with conn.transaction():
        with pytest.raises(ValueError, match="^COMPENSATION_CONFLICT$"):
            await compensate(conn, **args)
    assert await snapshot(live) == before
    # The prior terminal row and its events survive byte-for-byte: state, reason, timestamp.
    assert await _history(live, reservation_id) == history
    assert history[0][0] == terminal and history[0][1] == "existing history"


async def _history(live, reservation_id):
    row = await live["admin"].fetchrow(
        "SELECT state, release_reason, released_at FROM irrigation_resource_reservations "
        "WHERE reservation_id=$1",
        reservation_id,
    )
    events = await live["admin"].fetch(
        "SELECT * FROM irrigation_resource_reservation_events WHERE reservation_id=$1 ORDER BY 1",
        reservation_id,
    )
    return tuple(row), [tuple(e) for e in events]


async def test_missing_foreign_and_mixed_reservations_leave_all_rows_intact(live):
    compensate = _adapter()[0].compensate_dispatch_failure
    a = await reserve(live, ("n1",))
    b = await reserve(live, ("n2",))
    for change, code in [
        (
            {"reservation_ids": [a["reservation_ids"][0], str(uuid4())]},
            "COMPENSATION_RESERVATION_NOT_FOUND",
        ),
        ({"tenant_id": uuid4()}, "COMPENSATION_RESERVATION_NOT_FOUND"),
        (
            {"reservation_ids": [*a["reservation_ids"], *b["reservation_ids"]]},
            "COMPENSATION_GROUP_MISMATCH",
        ),
    ]:
        async with live["app"].transaction():
            with pytest.raises(ValueError, match=f"^{code}$"):
                await compensate(live["app"], **{**a, **change})
    assert await snapshot(live) == (["reserved", "reserved"], 0, 0)


async def test_port_error_caught_by_caller_rolls_back_rows_and_does_not_retry(live):
    compensate = _adapter()[0].compensate_dispatch_failure
    args = await reserve(live)
    conn = live["app"]
    calls = []
    real_port = args["execution_port"]

    class FailingPort:
        async def mark_dispatch_failed(self, conn, **kwargs):
            calls.append(kwargs)
            await real_port.mark_dispatch_failed(conn, **kwargs)
            raise TypeError("correlation_id rejected inside port after local outbox write")

    async with conn.transaction():
        with pytest.raises(TypeError, match="inside port"):
            await compensate(conn, **{**args, "execution_port": FailingPort()})
        assert await conn.fetchval("SELECT 1") == 1
    assert len(calls) == 1
    assert await snapshot(live) == (["reserved", "reserved"], 0, 0)


async def test_pre_trace_port_signature_is_bound_before_call(live):
    compensate = _adapter()[0].compensate_dispatch_failure
    args = await reserve(live, ("n1",))
    port = RecordingPort()
    async with live["app"].transaction():
        await compensate(live["app"], **{**args, "execution_port": port})
    assert port.calls == [(args["execution_request_ref"], args["reason"])]
    assert await snapshot(live) == (["cancelled"], 1, 0)


async def test_concurrent_reverse_order_replay_waits_then_preserves_one_outbox(live):
    import asyncpg

    compensate = _adapter()[0].compensate_dispatch_failure
    args = await reserve(live)
    first = live["app"]
    second = await asyncpg.connect(APP_DSN)
    task = None

    async def replay():
        async with second.transaction(isolation="read_committed"):
            await compensate(second, **{**args, "reservation_ids": args["reservation_ids"][::-1]})

    try:
        async with first.transaction(isolation="read_committed"):
            await compensate(first, **args)
            task = asyncio.create_task(replay())
            async with asyncio.timeout(10):
                while not await first.fetchval(
                    "SELECT pg_backend_pid() = ANY(pg_blocking_pids($1))", second.get_server_pid()
                ):
                    assert not task.done()
                    await asyncio.sleep(0.01)
        await asyncio.wait_for(task, timeout=10)
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await second.close()
    assert await snapshot(live) == (["cancelled", "cancelled"], 2, 1)


async def test_incomplete_first_attempts_preserve_group_for_full_compensation(live):
    compensate = _adapter()[0].compensate_dispatch_failure
    args = await reserve(live)
    conn = live["app"]
    for rid, reason in zip(
        args["reservation_ids"], ("first failure", "other failure"), strict=True
    ):
        async with conn.transaction():
            with pytest.raises(ValueError, match="^COMPENSATION_CONFLICT$"):
                await compensate(conn, **{**args, "reservation_ids": [rid], "reason": reason})
        assert await snapshot(live) == (["reserved", "reserved"], 0, 0)
    async with conn.transaction():
        await compensate(conn, **args)
        await compensate(conn, **args)
    assert await snapshot(live) == (["cancelled", "cancelled"], 2, 1)


# --- IRR-DISPATCH-PARTIAL-TERMINAL-RECOVERY-01 ---------------------------------------------
# A group whose members are PARTLY terminal is no longer a dead end: when no member of the group
# carries execution evidence, its 'reserved' members are provably cancellable and are released
# under the locked group; when any member carries evidence (a sibling ran), every live member
# may have executed and stays held, flagged in the group's one outbox record.

PARTIAL = "PARTIALLY_TERMINAL_RECOVERED"
PARTIAL_EVENT = "irrigation.reservation.partially_terminal_recovered"


async def _extra_node(live, key="n3"):
    node = uuid4()
    await live["admin"].execute(
        "insert into irrigation_hydraulic_nodes(id, tenant_id, project_id, node_type, elevation_m) "
        "values ($1,$2,$3,'valve',0)",
        node,
        live["tenant"],
        live["project"],
    )
    live[key] = node
    return node


async def _seed(live, reservation_id, state, *, activated=False):
    """Seed prior lifecycle history through the owner (v195 schema; U1 lacks v205).

    ``activated`` records an activation before a terminal state (e.g. cancelled after it ran).
    """
    rid = UUID(str(reservation_id))
    admin = live["admin"]
    async with admin.transaction():
        updated = await admin.fetchval(
            """UPDATE irrigation_resource_reservations
               SET state = $3,
                   activated_at = CASE WHEN $3 IN ('active', 'released') OR $4 THEN NOW()
                                       ELSE activated_at END,
                   released_at = CASE WHEN $3 IN ('released', 'expired', 'cancelled')
                                      THEN NOW() END,
                   release_reason = CASE WHEN $3 IN ('released', 'expired', 'cancelled')
                                         THEN 'existing history' END
               WHERE tenant_id = $1 AND reservation_id = $2 AND state = 'reserved'
               RETURNING reservation_id""",
            live["tenant"],
            rid,
            state,
            activated,
        )
        assert updated == rid, "fixture must seed the requested history"
        events = (["activated"] if state in ("active", "released") or activated else []) + (
            [state] if state in ("released", "expired", "cancelled") else []
        )
        for event_type in events:
            await admin.execute(
                """INSERT INTO irrigation_resource_reservation_events (
                       tenant_id, reservation_id, event_type, causation_id, correlation_id, payload
                   ) VALUES ($1, $2, $3, NULL, $2, jsonb_build_object('seeded', $3::text))""",
                live["tenant"],
                rid,
                event_type,
            )


async def _reserve_group(live, nodes):
    for node in nodes:
        if node not in live:
            await _extra_node(live, node)
    args = await reserve(live, nodes)
    return args, dict(zip(nodes, args["reservation_ids"], strict=True))


async def _admits(live, node, flow):
    """Run the REAL admission for one shared node, then roll it back."""
    from tests_v9.test_irr_f01_reservation_live_pg import _Port

    adapter, kernel = _adapter()
    conn = live["app"]
    tx = conn.transaction()
    await tx.start()
    try:
        await adapter.reserve_and_request_dispatch_db(
            conn,
            tenant_id=live["tenant"],
            project_id=live["project"],
            requested_start=START,
            requested_end=END,
            resources=[_req(kernel, node, "shared_capacity", flow, "10")],
            execution_ref_type="manual_execution",
            execution_ref_id=str(uuid4()),
            calculation_model_version="v1",
            execution_port=_Port(),
            correlation_id=uuid4(),
        )
        return True
    except adapter.CapacityNotAdmissible:
        return False
    finally:
        await tx.rollback()


async def _group_state(live, ids):
    rows = await live["admin"].fetch(
        "SELECT reservation_id, state, release_reason, released_at, activated_at "
        "FROM irrigation_resource_reservations WHERE reservation_id = ANY($1::uuid[]) "
        "ORDER BY reservation_id",
        [UUID(i) for i in ids],
    )
    events = await live["admin"].fetch(
        "SELECT reservation_id, event_type, payload FROM irrigation_resource_reservation_events "
        "WHERE reservation_id = ANY($1::uuid[]) ORDER BY reservation_id, event_type",
        [UUID(i) for i in ids],
    )
    outbox = await live["admin"].fetch(
        "SELECT event_type, payload FROM events WHERE tenant_id = $1 AND event_type = ANY($2) "
        "ORDER BY seq",
        live["tenant"],
        [PARTIAL_EVENT, "irrigation.reservation.dispatch_failed"],
    )
    return (
        {str(r["reservation_id"]): tuple(r) for r in rows},
        [tuple(e) for e in events],
        [(o["event_type"], json.loads(o["payload"])) for o in outbox],
    )


def _ids(*values):
    return tuple(sorted(str(v) for v in values))


async def _transition_function_present(live):
    return (
        await live["admin"].fetchval(
            "SELECT to_regprocedure('transition_irrigation_reservation(uuid,uuid,text,text,uuid,uuid)')"
        )
        is not None
    )


async def test_partially_terminal_group_releases_the_provably_cancellable_member(live):
    compensate = _adapter()[0].compensate_dispatch_failure
    args, m = await _reserve_group(live, ("n1", "n2"))
    await _seed(live, m["n1"], "expired")
    # Before recovery the surviving member still holds n2: 1 + 9.5 > 10.
    assert not await _admits(live, live["n2"], "9.5")
    async with live["app"].transaction():
        outcome = await compensate(live["app"], **args)
    assert outcome.outcome == PARTIAL and not outcome.replayed
    assert outcome.terminal_reservation_ids == _ids(m["n1"])
    assert outcome.released_reservation_ids == _ids(m["n2"])
    assert outcome.held_for_reconciliation_ids == ()
    # No member carries activation evidence, so the failed dispatch is recorded exactly once.
    assert outcome.dispatch_failed_emitted is True
    rows, events, outbox = await _group_state(live, args["reservation_ids"])
    assert rows[m["n1"]][1] == "expired" and rows[m["n2"]][1] == "cancelled"
    assert rows[m["n2"]][2] == args["reason"]
    cancelled = [e for e in events if e[0] == UUID(m["n2"]) and e[1] == "cancelled"]
    assert len(cancelled) == 1 and json.loads(cancelled[0][2])["outcome"] == PARTIAL
    assert [kind for kind, _ in outbox] == [PARTIAL_EVENT, "irrigation.reservation.dispatch_failed"]
    record = outbox[0][1]
    assert record["released_reservation_ids"] == [m["n2"]]
    assert record["held_for_reconciliation_ids"] == []
    assert record["reconciliation_required"] is False
    # The released member's capacity is free again.
    assert await _admits(live, live["n2"], "9.5")
    if await _transition_function_present(live):
        # Consistency with dispatch: the released member can never be activated afterwards,
        # so the execution cannot consume the capacity that was handed back.
        import asyncpg

        with pytest.raises(asyncpg.PostgresError, match="illegal reservation transition"):
            await live["admin"].fetchrow(
                "SELECT * FROM transition_irrigation_reservation($1,$2,'active',NULL,NULL,NULL)",
                live["tenant"],
                UUID(m["n2"]),
            )


@pytest.mark.parametrize(
    "evidence",
    ["active", "reserved_with_activation_history", "sibling_cancelled_after_activation"],
)
async def test_member_that_may_have_executed_is_held_and_flagged(live, evidence):
    compensate = _adapter()[0].compensate_dispatch_failure
    args, m = await _reserve_group(live, ("n1", "n2", "n3"))
    if evidence == "sibling_cancelled_after_activation":
        # The terminal sibling ran before an operator cancelled it: the dispatch was actuated,
        # so neither 'reserved' member is provably unexecuted.
        await _seed(live, m["n1"], "cancelled", activated=True)
    else:
        await _seed(live, m["n1"], "cancelled")
    if evidence == "active":
        await _seed(live, m["n3"], "active")
    elif evidence == "reserved_with_activation_history":
        # Ambiguous operational state: still 'reserved' but an activation was recorded.
        rid = UUID(m["n3"])
        await live["admin"].execute(
            """INSERT INTO irrigation_resource_reservation_events (
                   tenant_id, reservation_id, event_type, causation_id, correlation_id, payload
               ) VALUES ($1, $2, 'activated', NULL, $2, '{"seeded": "ambiguous"}'::jsonb)""",
            live["tenant"],
            rid,
        )
    before = await _group_state(live, args["reservation_ids"])
    async with live["app"].transaction():
        outcome = await compensate(live["app"], **args)
    assert outcome.outcome == PARTIAL
    assert outcome.terminal_reservation_ids == _ids(m["n1"])
    # One member's execution evidence covers the whole dispatch: nothing is released, and the
    # 'reserved' sibling n2 is held with n3 rather than called provably cancellable.
    assert outcome.released_reservation_ids == ()
    assert outcome.held_for_reconciliation_ids == _ids(m["n2"], m["n3"])
    # A member that may have executed contradicts "dispatch failed": no failure is emitted.
    assert outcome.dispatch_failed_emitted is False
    rows, events, outbox = await _group_state(live, args["reservation_ids"])
    # Every member is untouched: same rows, same history (only the outbox record is new).
    assert rows == before[0] and events == before[1]
    assert [kind for kind, _ in outbox] == [PARTIAL_EVENT]
    record = outbox[0][1]
    assert record["reconciliation_required"] is True
    assert record["released_reservation_ids"] == []
    assert record["held_for_reconciliation_ids"] == sorted([m["n2"], m["n3"]])
    assert record["terminal_reservation_ids"] == [m["n1"]]
    # Capacity: both held nodes are still reserved.
    assert not await _admits(live, live["n2"], "9.5")
    assert not await _admits(live, live["n3"], "9.5")
    # The held outcome replays exactly and writes nothing.
    after = await _group_state(live, args["reservation_ids"])
    async with live["app"].transaction():
        again = await compensate(live["app"], **args)
    assert (
        again.replayed and again.held_for_reconciliation_ids == outcome.held_for_reconciliation_ids
    )
    assert await _group_state(live, args["reservation_ids"]) == after


async def test_expiry_requires_transaction_and_read_committed_snapshot(live):
    from api import irrigation_reservation_lifecycle as lifecycle

    args, _ = await _reserve_group(live, ("n1", "n2"))
    conn = live["app"]
    before = await _group_state(live, args["reservation_ids"])
    with pytest.raises(ValueError, match="^EXPIRY_TRANSACTION_REQUIRED$"):
        await lifecycle.expire_due(conn, tenant_id=live["tenant"], now=END)
    assert await _group_state(live, args["reservation_ids"]) == before

    for isolation in ("repeatable_read", "serializable"):
        async with conn.transaction(isolation=isolation):
            with pytest.raises(ValueError, match="^EXPIRY_READ_COMMITTED_REQUIRED$"):
                await lifecycle.expire_due(conn, tenant_id=live["tenant"], now=END)
        assert await _group_state(live, args["reservation_ids"]) == before

    # The certification request role is not the lifecycle worker role. A valid
    # transaction must pass the guard, but must not be granted expiry authority
    # just for this test. Before the interval ends there is nothing to expire.
    async with conn.transaction(isolation="read_committed"):
        assert await lifecycle.expire_due(conn, tenant_id=live["tenant"], now=START) == 0
    assert await _group_state(live, args["reservation_ids"]) == before


async def test_elapsed_partial_recovery_members_are_not_silently_expired(live):
    from api import irrigation_reservation_lifecycle as lifecycle

    args, m = await _reserve_group(live, ("n1", "n2", "n3"))
    await _seed(live, m["n1"], "cancelled")
    await _seed(live, m["n3"], "active")
    async with live["app"].transaction():
        outcome = await _adapter()[0].compensate_dispatch_failure(live["app"], **args)
    assert outcome.held_for_reconciliation_ids == _ids(m["n2"], m["n3"])
    before = await _group_state(live, args["reservation_ids"])
    async with live["app"].transaction():
        assert await lifecycle.expire_due(live["app"], tenant_id=live["tenant"], now=END) == 0
        held = await lifecycle.held_partial_recovery(
            live["app"], tenant_id=live["tenant"], now=END, limit=2
        )
        assert _ids(*held) == _ids(m["n2"], m["n3"])
        assert await lifecycle.held_partial_recovery(live["app"], tenant_id=uuid4(), now=END) == []
    assert await _group_state(live, args["reservation_ids"]) == before


async def test_expiry_rechecks_a_hold_committed_after_candidate_snapshot(live, monkeypatch):
    from api import irrigation_reservation_lifecycle as lifecycle

    args, members = await _reserve_group(live, ("n1", "n2", "n3"))
    await _seed(live, members["n1"], "cancelled")
    await _seed(live, members["n3"], "active")
    conn = live["app"]
    async with conn.transaction():
        earlier_candidates = await conn.fetch(lifecycle.EXPIRED_SQL, live["tenant"], END)
    assert _ids(*(row["reservation_id"] for row in earlier_candidates)) == _ids(members["n2"])

    async with conn.transaction():
        outcome = await _adapter()[0].compensate_dispatch_failure(conn, **args)
    assert outcome.held_for_reconciliation_ids == _ids(members["n2"], members["n3"])

    # Simulate the candidate statement's older visibility without replacing the connection.
    # The second statement sees the committed event through the real restricted role.
    stale_sql = lifecycle.EXPIRED_SQL.replace(f" AND NOT {lifecycle._PARTIAL_HELD}", "")
    assert stale_sql != lifecycle.EXPIRED_SQL
    monkeypatch.setattr(lifecycle, "EXPIRED_SQL", stale_sql)
    before = await _group_state(live, args["reservation_ids"])
    async with conn.transaction():
        assert await lifecycle.expire_due(conn, tenant_id=live["tenant"], now=END) == 0
    assert await _group_state(live, args["reservation_ids"]) == before


async def test_partial_recovery_replay_is_idempotent_and_other_operations_conflict(live):
    compensate = _adapter()[0].compensate_dispatch_failure
    args, m = await _reserve_group(live, ("n1", "n2", "n3"))
    await _seed(live, m["n1"], "expired")
    conn = live["app"]
    async with conn.transaction():
        first = await compensate(conn, **args)
    assert first.released_reservation_ids == _ids(m["n2"], m["n3"])
    assert first.dispatch_failed_emitted is True
    after = await _group_state(live, args["reservation_ids"])
    async with conn.transaction():
        again = await compensate(
            conn, **{**args, "reservation_ids": list(args["reservation_ids"])[::-1]}
        )
    assert again.replayed and not first.replayed
    for field in (
        "outcome",
        "terminal_reservation_ids",
        "released_reservation_ids",
        "held_for_reconciliation_ids",
        "dispatch_failed_emitted",
    ):
        assert getattr(again, field) == getattr(first, field)
    assert await _group_state(live, args["reservation_ids"]) == after
    # Exactly one cancel event per released member and one failure record, despite the replay.
    _, events, outbox = after
    assert len([e for e in events if e[1] == "cancelled" and PARTIAL in e[2]]) == 2
    assert [kind for kind, _ in outbox] == [PARTIAL_EVENT, "irrigation.reservation.dispatch_failed"]
    for change in ({"reason": "different"}, {"execution_request_ref": str(uuid4())}):
        async with conn.transaction():
            with pytest.raises(ValueError, match="^COMPENSATION_CONFLICT$"):
                await compensate(conn, **{**args, **change})
    assert await _group_state(live, args["reservation_ids"]) == after


async def test_concurrent_partial_recovery_produces_one_outcome(live):
    import asyncpg

    compensate = _adapter()[0].compensate_dispatch_failure
    args, m = await _reserve_group(live, ("n1", "n2"))
    await _seed(live, m["n1"], "expired")
    first = live["app"]
    second = await asyncpg.connect(APP_DSN)
    task = None

    async def replay():
        async with second.transaction(isolation="read_committed"):
            return await compensate(
                second, **{**args, "reservation_ids": list(args["reservation_ids"])[::-1]}
            )

    try:
        async with first.transaction(isolation="read_committed"):
            winner = await compensate(first, **args)
            task = asyncio.create_task(replay())
            async with asyncio.timeout(10):
                while not await first.fetchval(
                    "SELECT pg_backend_pid() = ANY(pg_blocking_pids($1))", second.get_server_pid()
                ):
                    assert not task.done()
                    await asyncio.sleep(0.01)
        loser = await asyncio.wait_for(task, timeout=10)
    finally:
        if task is not None:
            task.cancel()
            await asyncio.gather(task, return_exceptions=True)
        await second.close()
    assert not winner.replayed and loser.replayed
    assert loser.released_reservation_ids == winner.released_reservation_ids == _ids(m["n2"])
    assert loser.held_for_reconciliation_ids == winner.held_for_reconciliation_ids == ()
    rows, events, outbox = await _group_state(live, args["reservation_ids"])
    assert [kind for kind, _ in outbox] == [PARTIAL_EVENT, "irrigation.reservation.dispatch_failed"]
    assert len([e for e in events if e[0] == UUID(m["n2"]) and e[1] == "cancelled"]) == 1


async def test_terminal_member_never_changes_during_partial_recovery(live):
    compensate = _adapter()[0].compensate_dispatch_failure
    args, m = await _reserve_group(live, ("n1", "n2"))
    # A released member proves the dispatch ran on n1; n2 has no receipt, which is not proof
    # that it never ran, so it is held rather than released.
    await _seed(live, m["n1"], "released")
    history = await _history(live, UUID(m["n1"]))
    async with live["app"].transaction():
        outcome = await compensate(live["app"], **args)
    assert outcome.outcome == PARTIAL
    assert outcome.terminal_reservation_ids == _ids(m["n1"])
    assert outcome.released_reservation_ids == ()
    assert outcome.held_for_reconciliation_ids == _ids(m["n2"])
    # Execution evidence in the group: the request is not declared dispatch_failed.
    assert outcome.dispatch_failed_emitted is False
    assert await _history(live, UUID(m["n1"])) == history
    assert history[0][0] == "released" and history[0][1] == "existing history"
    rows, _, outbox = await _group_state(live, args["reservation_ids"])
    assert rows[m["n2"]][1] == "reserved"
    assert [kind for kind, _ in outbox] == [PARTIAL_EVENT]
    assert not await _admits(live, live["n2"], "9.5")


async def test_partial_recovery_without_a_recording_port_writes_nothing(live):
    compensate = _adapter()[0].compensate_dispatch_failure
    args, m = await _reserve_group(live, ("n1", "n2"))
    await _seed(live, m["n1"], "expired")
    before = await _group_state(live, args["reservation_ids"])
    port = RecordingPort()
    async with live["app"].transaction():
        with pytest.raises(ValueError, match="^COMPENSATION_PARTIAL_RECOVERY_UNSUPPORTED$"):
            await compensate(live["app"], **{**args, "execution_port": port})
    assert not port.calls
    assert await _group_state(live, args["reservation_ids"]) == before


@pytest.mark.parametrize(
    "raise_after", ["record_partial_terminal_recovery", "mark_dispatch_failed"]
)
async def test_partial_recovery_port_error_caught_by_caller_rolls_back(live, raise_after):
    """A port error after its own outbox write leaves no trace of the partial recovery."""
    from api.irrigation_execution_request_port import EmitEventExecutionRequestPort

    compensate = _adapter()[0].compensate_dispatch_failure
    args, m = await _reserve_group(live, ("n1", "n2"))
    await _seed(live, m["n1"], "expired")
    calls = []

    class FailingPort(EmitEventExecutionRequestPort):
        async def record_partial_terminal_recovery(self, conn, **kwargs):
            event_id = await super().record_partial_terminal_recovery(conn, **kwargs)
            calls.append("record_partial_terminal_recovery")
            if raise_after == "record_partial_terminal_recovery":
                raise RuntimeError("port failed after its outbox write")
            return event_id

        async def mark_dispatch_failed(self, conn, **kwargs):
            await super().mark_dispatch_failed(conn, **kwargs)
            calls.append("mark_dispatch_failed")
            if raise_after == "mark_dispatch_failed":
                raise RuntimeError("port failed after its outbox write")

    async def outbox_rows():
        return await live["admin"].fetchval("SELECT count(*) FROM event_outbox")

    before = await _group_state(live, args["reservation_ids"])
    before_outbox = await outbox_rows()
    conn = live["app"]
    async with conn.transaction():
        with pytest.raises(RuntimeError, match="after its outbox write"):
            await compensate(conn, **{**args, "execution_port": FailingPort()})
        # The caller's transaction stays usable and commits, without the recovery's writes.
        assert await conn.fetchval("SELECT 1") == 1
    assert calls[-1] == raise_after
    assert await _group_state(live, args["reservation_ids"]) == before
    assert await outbox_rows() == before_outbox
    assert not await _admits(live, live["n2"], "9.5")
    # Not retried and not half-recorded: a later full attempt recovers the group normally.
    async with conn.transaction():
        outcome = await compensate(conn, **args)
    assert outcome.released_reservation_ids == _ids(m["n2"]) and not outcome.replayed
