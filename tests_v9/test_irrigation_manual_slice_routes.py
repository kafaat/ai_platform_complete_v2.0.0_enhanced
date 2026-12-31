"""Manual irrigation slice — route wiring of the live re-check, confirm actor/deviation, and
independent verification (IRR slice, owner decisions 2026-10-06).

The pure verdicts are unit-tested in ``test_irrx1_2_manual_execution_lifecycle.py``; these tests
prove the ROUTES call them at the moment of action and persist what the decisions require, with a
fake connection that records every statement (no database: route wiring, not SQL semantics —
the SQL/RLS behaviour is certified by ``test_irrx1_pcert_real_postgres.py``).
"""

from __future__ import annotations

import asyncio
import contextlib
import json
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

pytestmark = pytest.mark.unit

route = pytest.importorskip("api.routers.irrigation_engineering")
from api import decision_service_client  # noqa: E402
from fastapi import HTTPException  # noqa: E402

TENANT = "00000000-0000-0000-0000-00000000a11c"
OPERATOR = SimpleNamespace(tenant_id=TENANT, user_id="u-operator")
VERIFIER = SimpleNamespace(tenant_id=TENANT, user_id="u-verifier")


class FakeConn:
    def __init__(self, row: dict, *, confirmer: str | None = "u-operator", log=None):
        self.row = row
        self.confirmer = confirmer
        # optional event log [(from_state, to_state, actor)] — the lookup is then evaluated
        # against the SQL's own filter instead of returning a fixed confirmer.
        self.log = log
        self.executed: list[tuple[str, tuple]] = []
        self.has_well = False
        self.well_graph = False
        self.source_read_error = False
        self.source_reads: list[tuple] = []
        # DECISION-01: the execution's reservation rows (none by default) and every read of them.
        self.reservations: list[dict] = []
        self.reservation_reads: list[tuple] = []
        self.emergency_reason: str | None = None
        # DECISION-02: the water-quality gate reads the field's bound sources last (none here).
        self.water_gate_reads: list[tuple] = []
        self.water_gate_error = False
        # The field's water-source lock (ADR-0067) writes nothing, so it is kept apart.
        self.source_locks: list[str] = []
        self.source_lock_free = True

    @contextlib.asynccontextmanager
    async def transaction(self):
        yield

    async def fetchrow(self, sql, *args):
        return self.row

    async def fetchval(self, sql, *args):
        if sql.startswith("SELECT pg_try_advisory_xact_lock("):
            assert args[0].startswith("field-water-source:"), args
            self.source_locks.append(args[0])
            return self.source_lock_free
        if sql == "SELECT clock_timestamp()":
            return datetime.now(UTC)
        if "field_irrigation_source_assignments" in sql:
            self.source_reads.append(args)
            if self.source_read_error:
                raise TimeoutError("water source unavailable")
            return self.has_well
        if "canonical_irrigation_capability_graphs" in sql:
            self.source_reads.append(args)
            return self.well_graph
        if "emergency_reason" in sql:
            return self.emergency_reason
        assert "irrigation_manual_execution_events" in sql
        if self.log is None:
            return self.confirmer
        rows = [
            actor
            for frm, to, actor in self.log
            if to == "confirmed" and ("from_state='stopped'" not in sql or frm == "stopped")
        ]
        return rows[-1] if rows else None

    async def execute(self, sql, *args):
        self.executed.append((" ".join(sql.split()), args))

    async def fetch(self, sql, *args):
        if "field_irrigation_source_assignments" in sql:
            self.water_gate_reads.append(args)
            if self.water_gate_error:
                raise TimeoutError("water source unavailable")
            return []
        if "canonical_irrigation_capability_graphs" in sql:
            return []
        assert "irrigation_resource_reservations" in sql, sql
        self.reservation_reads.append(args)
        return self.reservations

    def events(self) -> list[dict]:
        return [
            json.loads(args[5])
            for sql, args in self.executed
            if sql.startswith("INSERT INTO irrigation_manual_execution_events")
        ]

    def updates(self) -> list[str]:
        return [sql for sql, _ in self.executed if sql.startswith("UPDATE")]


def _row(state: str, **kw) -> dict:
    now = datetime.now(UTC)
    base = {
        "execution_id": "11111111-1111-1111-1111-111111111111",
        "tenant_id": TENANT,
        "field_id": "fld-1",
        "season_id": "sea-1",
        "system_id": "sys-1",
        "recommendation_id": "xplan_1",
        "recommendation_digest": "c" * 64,
        "decision_id": "dec_1",
        "execution_plan_id": "xplan_1",
        "plan_digest": "c" * 64,
        "execution_mode": "manual_measured",
        "state": state,
        "target_depth_mm": 20.0,
        "target_volume_m3": 1000.0,
        "nominal_flow_m3_h": 100.0,
        "valid_from": now - timedelta(hours=12),
        "valid_until": now + timedelta(hours=12),
        "created_by": "u-planner",
        "started_at": now - timedelta(hours=11) if state == "stopped" else None,
        "stopped_at": now - timedelta(hours=1) if state == "stopped" else None,
    }
    base.update(kw)
    return base


def _bound_state(**kw) -> dict:
    base = {
        "status": "ok",
        "authoritative": True,
        "execution_plan_id": "xplan_1",
        "decision_id": "dec_1",
        "plan_digest": "c" * 64,
        "review_state": "approved",
        "decision_value_digest": "d" * 64,
        "current_decision_value_digest": "d" * 64,
        "bound": True,
        "operation_type": "manual_irrigation",
        "plan_state": "planned",
        "advice_check": {"refusal": None, "question": None},
    }
    base.update(kw)
    return base


UNSAID = object()  # a key that an older decision-service does not send


def _install(monkeypatch, conn: FakeConn, *, state=None, raises: int | None = None):
    @contextlib.asynccontextmanager
    async def _tc(_user):
        yield conn

    calls = []

    async def _plan_state(plan_id, *, tenant_id=None):
        calls.append((plan_id, tenant_id))
        if raises:
            raise HTTPException(status_code=raises, detail="down")
        said = {
            **_bound_state(
                planned_start=conn.row["valid_from"].isoformat(),
                planned_end=conn.row["valid_until"].isoformat(),
            ),
            **(state or {}),
        }
        return {key: value for key, value in said.items() if value is not UNSAID}

    monkeypatch.setattr(route, "tenant_connection", _tc)
    monkeypatch.setattr(route, "get_execution_plan_state", _plan_state)
    return calls


def _start(conn, user=OPERATOR):
    req = route.ManualExecutionTransitionRequest(target_state="started")
    return asyncio.run(
        route.transition_manual_execution_endpoint(conn.row["execution_id"], req, user=user)
    )


# ── start: the live re-check is made, and its verdict governs ───────────────────────────
def test_start_rechecks_the_live_plan_and_records_what_it_verified(monkeypatch):
    conn = FakeConn(_row("approved"))
    calls = _install(monkeypatch, conn)
    out = _start(conn)
    assert out["state"] == "started"
    assert calls == [("xplan_1", TENANT)]
    proof = conn.events()[0]["plan_recheck"]
    assert proof["decision_value_digest"] == "d" * 64
    assert proof["operation_type"] == "manual_irrigation"
    assert proof["plan_state"] == "planned"
    assert proof["planned_start"] == conn.row["valid_from"].isoformat()
    assert proof["planned_end"] == conn.row["valid_until"].isoformat()


@pytest.mark.parametrize(
    ("state", "raises", "reason"),
    [
        (_bound_state(plan_digest="f" * 64), None, "APPROVED_PLAN_DIGEST_CHANGED"),
        (_bound_state(review_state="rejected"), None, "APPROVAL_WITHDRAWN"),
        (
            _bound_state(current_decision_value_digest="e" * 64),
            None,
            "APPROVED_DECISION_VERSION_CHANGED",
        ),
        (None, 503, "APPROVED_PLAN_RECHECK_UNAVAILABLE"),
        (None, 404, "APPROVED_PLAN_NOT_FOUND"),
    ],
)
def test_start_fails_closed_and_writes_nothing(monkeypatch, state, raises, reason):
    conn = FakeConn(_row("approved"))
    _install(monkeypatch, conn, state=state, raises=raises)
    with pytest.raises(HTTPException) as exc:
        _start(conn)
    assert exc.value.status_code == 409 and exc.value.detail == reason
    assert conn.executed == []


@pytest.mark.parametrize(
    ("has_well", "well_graph", "source_read_error", "reason"),
    [
        (True, False, False, "AQUIFER_MANUAL_RESERVATION_REQUIRED"),
        (False, True, False, "AQUIFER_MANUAL_RESERVATION_REQUIRED"),
        (None, False, False, "water_source_binding_unresolved"),
        (False, False, True, "water_source_binding_unresolved"),
    ],
)
def test_start_obeys_owner_water_source_gate(
    monkeypatch, has_well, well_graph, source_read_error, reason
):
    conn = FakeConn(_row("approved"))
    conn.has_well = has_well
    conn.well_graph = well_graph
    conn.source_read_error = source_read_error
    _install(monkeypatch, conn)
    with pytest.raises(HTTPException) as exc:
        _start(conn)
    assert exc.value.status_code == 409 and exc.value.detail == reason
    assert conn.executed == []
    field, start, end, tenant = conn.source_reads[0]
    assert (field, tenant, end) == (conn.row["field_id"], TENANT, conn.row["valid_until"])
    assert conn.row["valid_from"] <= start < end
    if has_well is False and not source_read_error:
        assert conn.source_reads[1] == (TENANT, conn.row["field_id"], conn.row["season_id"])


def test_non_well_start_reads_both_owner_sources(monkeypatch):
    conn = FakeConn(_row("approved"))
    _install(monkeypatch, conn)
    assert _start(conn)["state"] == "started"
    assert len(conn.source_reads) == 2
    assert conn.source_reads[1] == (TENANT, conn.row["field_id"], conn.row["season_id"])
    assert len(conn.updates()) == 1
    assert len(conn.events()) == 1


@pytest.mark.parametrize(("current", "target"), [("started", "stopped"), ("approved", "cancelled")])
def test_stop_and_cancel_remain_available_when_water_source_read_is_down(
    monkeypatch, current, target
):
    conn = FakeConn(_row(current))
    conn.source_read_error = True
    calls = _install(monkeypatch, conn)
    req = route.ManualExecutionTransitionRequest(target_state=target)
    out = asyncio.run(
        route.transition_manual_execution_endpoint(conn.row["execution_id"], req, user=OPERATOR)
    )
    assert out["state"] == target
    assert conn.source_reads == [] and calls == []
    assert len(conn.updates()) == 1


# ── the advice behind the plan (ADR-0055): asked before water runs, recorded after ───────
QUESTION = {"receipt_id": "6f1f8f0e-5d0a-4c55-9d55-0000000a0055", "field_id": "fld-1"}


def _of_advice(monkeypatch, answer=None):
    """What the platform finds when it compares the field with the one the advice was about."""
    asked = []

    async def compared(_conn, question, tenant, *, starting):
        asked.append((question, tenant, starting))
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(decision_service_client, "asked_advice_refusal", compared)
    return asked


def _go(conn, target):
    req = route.ManualExecutionTransitionRequest(target_state=target)
    return asyncio.run(
        route.transition_manual_execution_endpoint(conn.row["execution_id"], req, user=OPERATOR)
    )


FORWARD = [("recommended", "approved"), ("approved", "started")]


@pytest.mark.parametrize(("current", "target"), FORWARD)
def test_a_run_goes_ahead_only_while_the_advice_behind_it_holds(monkeypatch, current, target):
    asking = {"advice_check": {"refusal": None, "question": QUESTION}}
    expired = {"advice_check": {"refusal": "receipt_expired", "question": None}}
    for state, answer, status, reason in (
        (asking, "field_changed_since_advice", 409, "field_changed_since_advice"),
        (asking, TimeoutError("database"), 503, "advice_field_check_unavailable"),
        (expired, None, 409, "receipt_expired"),
    ):
        conn = FakeConn(_row(current))
        _install(monkeypatch, conn, state=state)
        asked = _of_advice(monkeypatch, answer)
        with pytest.raises(HTTPException) as refused:
            _go(conn, target)
        assert refused.value.status_code == status and conn.executed == []
        said = refused.value.detail
        assert (said if isinstance(said, str) else said["reason"]) == reason
        assert asked == ([] if state is expired else [(QUESTION, TENANT, True)])
    conn = FakeConn(_row(current))
    _install(monkeypatch, conn, state=asking)
    _of_advice(monkeypatch)
    assert _go(conn, target)["state"] == target


def test_a_start_on_advice_older_than_the_farm_allows_says_the_limit(monkeypatch):
    conn = FakeConn(_row("approved"))
    _install(monkeypatch, conn, state={"advice_check": {"refusal": None, "question": QUESTION}})
    _of_advice(monkeypatch, "advice_older_than_farm_limit:6")
    with pytest.raises(HTTPException) as refused:
        _go(conn, "started")
    said = refused.value.detail
    assert (refused.value.status_code, said["reason"]) == (409, "advice_older_than_farm_limit")
    assert "إعدادات المزرعة (6 ساعة)" in said["message_ar"] and conn.executed == []
    from api import irrigation_manual_execution

    with pytest.raises(irrigation_manual_execution.ApprovedPlanRefused) as named:
        irrigation_manual_execution._refuse_advice("advice_older_than_farm_limit:6")
    assert str(named.value) == "advice_older_than_farm_limit"


OLDER = {"advice_check": UNSAID, "field_id": "fld-1"}


def _older(monkeypatch, answer):
    """The list of decisions of a decision-service that says nothing of advice with the plan."""

    async def decisions(path, *, params=None, tenant_id=None):
        assert (path, params["field_id"], tenant_id) == ("/v1/decisions", "fld-1", TENANT)
        if isinstance(answer, Exception):
            raise answer
        return answer

    monkeypatch.setattr(decision_service_client, "decision_get_json", decisions)


@pytest.mark.parametrize(("current", "target"), FORWARD)
@pytest.mark.parametrize(
    ("listed", "refused"),
    [
        ([{"decision_id": "dec_1", "decision_value": {"advice_audit_receipt": {}}}], True),
        ([{"decision_id": "dec_1", "decision_value": '{"advice_audit_receipt": {}}'}], True),
        ([{"decision_id": "dec_1", "decision_value": {"mm": 12}}], False),
        ([{"decision_id": "dec_2", "decision_value": {"advice_audit_receipt": {}}}], False),
        (HTTPException(503, "down"), False),
    ],
)
def test_an_older_decision_service_stops_only_what_is_known_to_cite_advice(
    monkeypatch, current, target, listed, refused
):
    """It does not say with the plan what it would refuse, so its list of decisions is read."""

    _older(monkeypatch, listed if isinstance(listed, Exception) else {"decisions": listed})
    conn = FakeConn(_row(current))
    _install(monkeypatch, conn, state=OLDER)
    if not refused:
        assert _go(conn, target)["state"] == target
        return
    with pytest.raises(HTTPException) as stopped:
        _go(conn, target)
    assert (stopped.value.status_code, stopped.value.detail) == (
        503,
        "advice_field_check_unavailable",
    )
    assert conn.executed == []


NO_ANSWER = [
    # A check that is there and does not say both things, or says them in another shape.
    *(
        ({"advice_check": check, "field_id": "fld-1"}, {"decisions": []})
        for check in (
            None,
            "ok",
            {},
            {"refusal": None},
            {"question": None},
            {"refusal": "", "question": None},
            {"refusal": 7, "question": None},
            {"refusal": None, "question": {}},
            {"refusal": None, "question": {"receipt_id": "r"}},
        )
    ),
    # An older service whose list of decisions is not the list it should be.
    *(
        (OLDER, listed)
        for listed in (
            json.JSONDecodeError("not JSON", "<html>", 0),
            {"value": []},
            {"decisions": None},
            {"decisions": ["dec_1"]},
            {"decisions": [{"decision_id": "dec_1", "decision_value": "{not json"}]},
            {"decisions": [{"decision_id": "dec_1", "decision_value": ["mm", 12]}]},
        )
    ),
]


@pytest.mark.parametrize(("state", "listed"), NO_ANSWER)
def test_an_answer_that_cannot_be_read_is_not_a_yes(monkeypatch, state, listed):
    """No water runs on it, a run is stopped as ever, and one that ran is recorded with the reason."""
    _older(monkeypatch, listed)
    for current, target in FORWARD:
        conn = FakeConn(_row(current))
        _install(monkeypatch, conn, state=state)
        with pytest.raises(HTTPException) as refused:
            _go(conn, target)
        said = (refused.value.status_code, refused.value.detail)
        assert said == (503, "advice_field_check_unavailable") and conn.executed == []
    conn = FakeConn(_row("started"))
    calls = _install(monkeypatch, conn, state=state)
    assert _go(conn, "stopped")["state"] == "stopped" and calls == []
    conn = FakeConn(_row("stopped"))
    _install(monkeypatch, conn, state=state)
    assert _confirm(conn).plan_violations == ["advice_field_check_unavailable"]


# ── confirm: re-check against the executed window, actor + deviation recorded ───────────
def _confirm(conn, user=OPERATOR, **kw):
    row = conn.row
    base = dict(
        started_at=row["valid_from"] + timedelta(hours=1),
        stopped_at=row["valid_from"] + timedelta(hours=11),
        completion_ratio=1,
        meter_start_m3=100,
        meter_end_m3=1100,
    )
    base.update(kw)
    req = route.ManualExecutionConfirmRequest(
        confirmation=route.ManualExecutionConfirmation(**base)
    )
    return asyncio.run(route.confirm_manual_execution(row["execution_id"], req, user=user))


def test_confirm_records_the_confirming_actor_and_the_live_recheck(monkeypatch):
    conn = FakeConn(_row("stopped"))
    _install(monkeypatch, conn)
    result = _confirm(conn, meter_end_m3=900, deviation_reason="pump tripped")
    assert result.deviation_pct == pytest.approx(-0.2)
    event = conn.events()[0]
    assert event["to"] == "confirmed" and event["actor"] == "u-operator"
    assert event["deviation_reason"] == "pump tripped"
    assert event["plan_recheck"]["plan_digest"] == "c" * 64


def test_confirm_beyond_tolerance_without_reason_is_422_and_writes_nothing(monkeypatch):
    conn = FakeConn(_row("stopped"))
    _install(monkeypatch, conn)
    with pytest.raises(HTTPException) as exc:
        _confirm(conn, meter_end_m3=800)
    assert exc.value.status_code == 422
    assert conn.executed == []


def test_confirm_of_an_execution_past_its_window_is_recorded_and_flagged(monkeypatch):
    late = datetime.now(UTC) + timedelta(hours=12, minutes=5)
    conn = FakeConn(_row("stopped", stopped_at=late))
    _install(monkeypatch, conn)
    result = _confirm(conn, stopped_at=late)
    assert result.plan_violations == ["EXECUTED_OUTSIDE_APPROVED_WINDOW"]
    assert conn.events()[0]["plan_recheck"]["violations"] == result.plan_violations


@pytest.mark.parametrize(
    ("check", "answer", "reason"),
    [
        ({"refusal": None, "question": QUESTION}, "field_changed_since_advice", None),
        ({"refusal": None, "question": QUESTION}, OSError(), "advice_field_check_unavailable"),
        ({"refusal": "receipt_expired", "question": None}, None, "receipt_expired"),
    ],
)
def test_water_that_ran_on_void_advice_is_recorded_with_the_reason(
    monkeypatch, check, answer, reason
):
    """Real use is never refused, whatever became of the advice or of the database that knows."""
    conn = FakeConn(_row("stopped"))
    _install(monkeypatch, conn, state={"advice_check": check})
    asked = _of_advice(monkeypatch, answer)
    result = _confirm(conn)
    # ADR-0064: the farm's own age of advice was asked before the start, and not of a run that is over.
    assert all(starting is False for *_, starting in asked)
    assert result.plan_violations == [reason or answer]
    assert conn.events()[0]["plan_recheck"]["violations"] == result.plan_violations


def test_confirm_of_times_the_recorded_run_contradicts_is_refused(monkeypatch):
    conn = FakeConn(_row("stopped"))
    _install(monkeypatch, conn)
    with pytest.raises(HTTPException) as exc:
        _confirm(conn, stopped_at=conn.row["stopped_at"] + timedelta(minutes=16))
    assert exc.value.detail == "EXECUTED_TIMES_CONTRADICT_RECORDED_RUN"
    assert conn.executed == []


# ── verify: independent, and a refusal leaves a record ─────────────────────────────────
def _verify(conn, user, **kw):
    base = dict(
        as_applied_digest="a" * 64,
        reviewer_id="ignored-client-value",
        reviewed_at=datetime.now(UTC),
        evidence_digests=["b" * 64],
        volume_verified=True,
        timing_verified=True,
        field_verified=True,
    )
    base.update(kw)
    req = route.ManualExecutionVerifyRequest(verification=route.ManualVerificationInput(**base))
    return asyncio.run(route.verify_manual_execution(conn.row["execution_id"], req, user=user))


@pytest.mark.parametrize("who", ["u-operator", "u-planner"])
def test_the_confirmer_or_creator_cannot_verify(monkeypatch, who):
    conn = FakeConn(_row("confirmed", as_applied={}, confirmation={}, as_applied_digest="a" * 64))
    _install(monkeypatch, conn)
    with pytest.raises(HTTPException) as exc:
        _verify(conn, SimpleNamespace(tenant_id=TENANT, user_id=who))
    assert exc.value.detail == "VERIFIER_MUST_BE_INDEPENDENT"
    assert conn.executed == []


def test_an_execution_without_a_recorded_confirmer_cannot_be_verified(monkeypatch):
    conn = FakeConn(
        _row("confirmed", as_applied={}, confirmation={}, as_applied_digest="a" * 64),
        confirmer=None,
    )
    _install(monkeypatch, conn)
    with pytest.raises(HTTPException) as exc:
        _verify(conn, VERIFIER)
    assert exc.value.detail == "CONFIRMER_NOT_RECORDED"


def test_a_rejected_verification_does_not_replace_the_confirmer(monkeypatch):
    # A refusal is appended as confirmed→confirmed by the VERIFIER. The confirmer is the actor of
    # the stopped→confirmed transition only — else, after one refusal, the real confirmer could
    # verify their own measurement and the refused verifier could never retry.
    log = [("stopped", "confirmed", "u-operator"), ("confirmed", "confirmed", "u-verifier")]
    row = _row("confirmed", as_applied={}, confirmation={}, as_applied_digest="a" * 64)
    conn = FakeConn(row, log=log)
    _install(monkeypatch, conn)
    with pytest.raises(HTTPException) as exc:
        _verify(conn, OPERATOR)
    assert exc.value.detail == "VERIFIER_MUST_BE_INDEPENDENT"
    retry = FakeConn(dict(row), log=log)
    _install(monkeypatch, retry)
    with pytest.raises(HTTPException) as exc:
        _verify(retry, VERIFIER, volume_verified=False)
    assert exc.value.detail != "VERIFIER_MUST_BE_INDEPENDENT"  # the verifier may retry


def test_a_refused_verification_is_recorded_before_the_refusal(monkeypatch):
    conn = FakeConn(_row("confirmed", as_applied={}, confirmation={}, as_applied_digest="a" * 64))
    _install(monkeypatch, conn)
    with pytest.raises(HTTPException) as exc:
        _verify(conn, VERIFIER, volume_verified=False)
    assert exc.value.status_code == 409
    assert conn.updates() == []  # no state change
    (event,) = conn.events()
    assert event["verification_rejected"] is True and event["actor"] == "u-verifier"
    assert "VOLUME_NOT_VERIFIED" in event["blocking_reasons"]


# ── completion event: produced from the reconciled state, consumed idempotently ──────────
class ReconcileConn(FakeConn):
    """fetchrow: 1st = existing reconciliation (None), 2nd = the verified execution."""

    def __init__(self, row, *, existing=None):
        super().__init__(row)
        self._fetchrows = [existing, row]

    async def fetchrow(self, sql, *args):
        return self._fetchrows.pop(0)

    async def fetchval(self, sql, *args):
        return 30.0  # depletion before

    async def fetch(self, sql, *args):
        # the past day's ledger chain (the execution stopped on 2026-10-06): no stored rows
        assert "FROM water_ledger" in sql, sql
        return []


def _verified_row():
    stopped = datetime(2026, 10, 6, 6, 0, tzinfo=UTC)
    return _row(
        "verified",
        ledger_eligible=True,
        verification_digest="e" * 64,
        as_applied_digest="a" * 64,
        as_applied={
            "actual_volume_m3": 900.0,
            "actual_depth_mm": 18.0,
            "deviation_pct": -0.1,
            "deviation_reason": None,
        },
        confirmation={"stopped_at": stopped.isoformat()},
    )


def test_reconcile_emits_the_completion_event_in_the_same_transaction(monkeypatch):
    conn = ReconcileConn(_verified_row())
    _install(monkeypatch, conn)
    asyncio.run(
        route.reconcile_manual_execution_to_water_ledger(conn.row["execution_id"], user=VERIFIER)
    )
    emits = [args for sql, args in conn.executed if sql.startswith("SELECT emit_event(")]
    assert len(emits) == 1
    event_type, entity_type, entity_id, tenant, payload, _source, actor = emits[0]
    assert event_type == "irrigation.execution.completed"
    assert (entity_type, entity_id, tenant, actor) == (
        "irrigation_manual_execution",
        conn.row["execution_id"],
        TENANT,
        "u-verifier",
    )
    body = json.loads(payload)
    assert body["source"] == "manual"
    assert body["planned_depth_mm"] == 20.0 and body["applied_depth_mm"] == 18.0
    assert body["source_digests"]["plan_digest"] == "c" * 64
    # the emit is the LAST statement: it exists iff the reconciliation was written before it
    assert conn.executed[-1][0].startswith("SELECT emit_event(")


def test_a_replayed_reconcile_emits_nothing(monkeypatch):
    conn = ReconcileConn(_verified_row(), existing={"payload": {"status": "reconciled"}})
    _install(monkeypatch, conn)
    out = asyncio.run(
        route.reconcile_manual_execution_to_water_ledger(conn.row["execution_id"], user=VERIFIER)
    )
    assert out["idempotent_replay"] is True
    assert not [sql for sql, _ in conn.executed if sql.startswith("SELECT emit_event(")]


class UnbookedReconcileConn(ReconcileConn):
    """The field has no persisted application efficiency: the water cannot enter the ledger."""

    def __init__(self, row, **kw):
        super().__init__(row, **kw)
        self.ledger_writes = 0

    async def fetchval(self, sql, *args):
        if "irrigation_efficiency_pct" in sql:
            return None
        if "INSERT INTO water_ledger" in sql:
            self.ledger_writes += 1
        return 30.0


def test_unbooked_verified_water_is_not_reconciled_and_stays_retryable(monkeypatch):
    """Measured before: the route stored a 'reconciled' row, moved the execution to
    'reconciled' and emitted the completion with ledger_booked=False, so the water could never
    be booked later. Now nothing is written, the execution stays 'verified' and the 409 says
    why; the same request books the water once the efficiency is set."""
    conn = UnbookedReconcileConn(_verified_row())
    _install(monkeypatch, conn)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            route.reconcile_manual_execution_to_water_ledger(
                conn.row["execution_id"], user=VERIFIER
            )
        )
    assert exc.value.status_code == 409
    detail = exc.value.detail
    assert detail["code"] == "VERIFIED_WATER_NOT_BOOKED" and detail["retryable"] is True
    assert detail["ledger_booked"] is False and detail["applied_depth_mm"] == 18.0
    assert any("application_efficiency_unknown" in n for n in detail["ledger_limitations"])
    assert conn.ledger_writes == 0
    written = [sql for sql, _ in conn.executed if "advisory" not in sql]
    assert written == [], f"an unbooked reconcile wrote {written}"
    # positive control: the efficiency set, the same request reconciles and emits once
    booked = ReconcileConn(_verified_row())
    _install(monkeypatch, booked)
    out = asyncio.run(
        route.reconcile_manual_execution_to_water_ledger(booked.row["execution_id"], user=VERIFIER)
    )
    assert out["status"] == "reconciled" and out["ledger_booked"] is True
    # a past day: the result says what was rebuilt and whether any balance is stale
    assert out["balance_recomputed_by_worker"] is False
    assert (out["ledger_recomputed_dates"], out["ledger_chain_stale_from"]) == ([], None)
    assert len([1 for sql, _ in booked.executed if sql.startswith("SELECT emit_event(")]) == 1


class OutcomeConn:
    def __init__(self, reconciliation, inserted=True):
        self.reconciliation = reconciliation
        self.inserted = inserted
        self.inserts: list[tuple] = []

    async def fetchrow(self, sql, *args):
        return self.reconciliation

    async def fetchval(self, sql, *args):
        self.inserts.append(args)
        return "row-id" if self.inserted else None


def _completion(**kw):
    base = {
        "source": "manual",
        "execution_id": "11111111-1111-1111-1111-111111111111",
        "execution_plan_id": "xplan_1",
        "decision_id": "dec_1",
        "field_id": "fld-1",
        "season_id": "sea-1",
        "planned_depth_mm": 20.0,
        "applied_depth_mm": 18.0,
        "observed_at": "2026-10-06T06:00:00+00:00",
        "ledger_event_digest": "l" * 64,
        "source_digests": {"plan_digest": "c" * 64},
    }
    base.update(kw)
    return base


def _outcome(conn, payload, event_id="evt-1"):
    from api.irrigation_closed_loop_runtime import record_manual_execution_outcome

    return asyncio.run(
        record_manual_execution_outcome(conn, tenant_id=TENANT, event_id=event_id, payload=payload)
    )


def test_the_outcome_separates_the_three_questions_and_claims_only_adherence():
    conn = OutcomeConn({"ledger_event_digest": "l" * 64, "applied_depth_mm": 18.0})
    out = _outcome(conn, _completion())
    assert out["status"] == "recorded" and out["outcome_status"] == "degraded"
    assert out["executed_as_approved"] == "yes"
    body = json.loads(conn.inserts[0][6])
    assert body["questions"]["outcome_improved"]["answer"] == "not_measured"
    assert body["questions"]["attributable_effect"]["answer"] == "not_established"
    assert body["cost"]["status"] == "not_computed"


def test_a_deviation_beyond_tolerance_is_not_called_executed_as_approved():
    conn = OutcomeConn({"ledger_event_digest": "l" * 64, "applied_depth_mm": 12.0})
    out = _outcome(conn, _completion(applied_depth_mm=12.0, deviation_reason="pump tripped"))
    assert out["executed_as_approved"] == "deviated_with_stated_reason"


def test_the_measurement_time_is_the_producers_observed_at_not_the_delivery_time():
    conn = OutcomeConn({"ledger_event_digest": "l" * 64, "applied_depth_mm": 18.0})
    _outcome(conn, _completion())
    assert conn.inserts[0][8] == datetime(2026, 10, 6, 6, 0, tzinfo=UTC)


def test_a_duplicate_delivery_is_a_replay_not_a_second_outcome():
    conn = OutcomeConn({"ledger_event_digest": "l" * 64, "applied_depth_mm": 18.0}, inserted=False)
    assert _outcome(conn, _completion())["status"] == "replay"


def test_an_event_before_its_reconciliation_is_visible_is_retried_not_dropped():
    from api.irrigation_closed_loop_runtime import ManualOutcomeNotReady

    with pytest.raises(ManualOutcomeNotReady):
        _outcome(OutcomeConn(None), _completion())
    assert not issubclass(ManualOutcomeNotReady, (ValueError, KeyError, TypeError))  # ⇒ NAK


@pytest.mark.parametrize(
    ("payload", "reason"),
    [
        (_completion(ledger_event_digest="z" * 64), "MANUAL_COMPLETION_DIGEST_MISMATCH"),
        ({"source": "manual"}, "MANUAL_COMPLETION_FIELDS_REQUIRED"),
        # the reconciled depth is authoritative: a payload keeping the valid digest but carrying
        # another applied depth must not become an adherence result
        (_completion(applied_depth_mm=25.0), "MANUAL_COMPLETION_APPLIED_DEPTH_MISMATCH"),
        (
            {k: v for k, v in _completion().items() if k != "observed_at"},
            "MANUAL_COMPLETION_FIELDS_REQUIRED:observed_at",
        ),
    ],
)
def test_a_malformed_or_forged_completion_is_terminated(payload, reason):
    conn = OutcomeConn({"ledger_event_digest": "l" * 64, "applied_depth_mm": 18.0})
    with pytest.raises(ValueError, match=reason):
        _outcome(conn, payload)


def test_owner_window_mismatch_refuses_the_start_before_any_write(monkeypatch):
    conn = FakeConn(_row("approved"))
    _install(
        monkeypatch,
        conn,
        state=_bound_state(planned_end=(conn.row["valid_until"] - timedelta(hours=1)).isoformat()),
    )
    with pytest.raises(HTTPException) as exc:
        _start(conn)
    assert exc.value.status_code == 409
    assert exc.value.detail == "APPROVED_PLAN_WINDOW_MISMATCH"
    assert conn.executed == []
    assert conn.source_reads == []


# ── DECISION-01: reservation wiring (SQL semantics: test_manual_irrigation_reservation_live_pg) ──
@pytest.mark.parametrize(
    ("current", "target", "extra", "reason"),
    [
        (
            "approved",
            "started",
            {"aquifer_budget_digest": "a" * 64},
            "AQUIFER_BUDGET_DIGEST_ONLY_AT_APPROVAL",
        ),
        (
            "recommended",
            "approved",
            {"emergency_reason": "pump on site now"},
            "EMERGENCY_REASON_ONLY_AT_START",
        ),
    ],
)
def test_reservation_fields_are_refused_outside_their_transition(
    monkeypatch, current, target, extra, reason
):
    conn = FakeConn(_row(current))
    _install(monkeypatch, conn)
    req = route.ManualExecutionTransitionRequest(target_state=target, **extra)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            route.transition_manual_execution_endpoint(conn.row["execution_id"], req, user=OPERATOR)
        )
    assert (exc.value.status_code, exc.value.detail) == (422, reason)
    assert conn.executed == []


def test_approving_a_non_well_field_reserves_nothing(monkeypatch):
    conn = FakeConn(_row("recommended"))
    _install(monkeypatch, conn)
    req = route.ManualExecutionTransitionRequest(target_state="approved")
    out = asyncio.run(
        route.transition_manual_execution_endpoint(conn.row["execution_id"], req, user=OPERATOR)
    )
    assert out == {"execution_id": conn.row["execution_id"], "state": "approved"}
    assert conn.reservation_reads == [] and len(conn.source_reads) == 4
    assert "water_reservation" not in conn.events()[0]


def test_an_emergency_well_start_is_a_recorded_exception(monkeypatch):
    conn = FakeConn(_row("approved"))
    conn.has_well = True
    _install(monkeypatch, conn)
    req = route.ManualExecutionTransitionRequest(
        target_state="started", emergency_reason="frost protection, pump on site"
    )
    out = asyncio.run(
        route.transition_manual_execution_endpoint(conn.row["execution_id"], req, user=OPERATOR)
    )
    assert out["state"] == "started"
    event = conn.events()[0]
    assert event["water_reservation"] == {
        "exception": "AQUIFER_EMERGENCY_UNRESERVED_START",
        "refused_reason": "AQUIFER_MANUAL_RESERVATION_REQUIRED",
        "emergency_reason": "frost protection, pump on site",
        "shared_resource_id": None,
        "water_source_ids": [],
        "planned_m3": "1000.0",
    }
    assert event["emergency_reason"] == "frost protection, pump on site"


@pytest.mark.parametrize("emergency", [None, "frost protection, pump on site"])
def test_an_unreadable_water_gate_refuses_the_start(monkeypatch, emergency):
    """The last check before water flows fails closed; an emergency reason does not pass it."""
    conn = FakeConn(_row("approved"))
    conn.has_well = emergency is not None
    conn.water_gate_error = True
    _install(monkeypatch, conn)
    req = route.ManualExecutionTransitionRequest(target_state="started", emergency_reason=emergency)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            route.transition_manual_execution_endpoint(conn.row["execution_id"], req, user=OPERATOR)
        )
    assert (exc.value.status_code, exc.value.detail) == (409, "water_source_binding_unresolved")
    assert conn.water_gate_reads == [(TENANT, conn.row["field_id"])]
    assert conn.executed == []


def test_cancelling_after_a_reserved_start_requires_settlement(monkeypatch):
    conn = FakeConn(_row("stopped"))
    conn.reservations = [
        {
            "reservation_id": "r-1",
            "evaluation_id": "e-1",
            "state": "active",
            "shared_resource_id": "cert-fixture:aquifer",
        }
    ]
    _install(monkeypatch, conn)
    req = route.ManualExecutionTransitionRequest(target_state="cancelled")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            route.transition_manual_execution_endpoint(conn.row["execution_id"], req, user=OPERATOR)
        )
    assert (exc.value.status_code, exc.value.detail) == (409, "AQUIFER_MANUAL_SETTLEMENT_REQUIRED")
    assert conn.executed == []


def test_confirm_without_a_reservation_stores_the_as_applied_unchanged(monkeypatch):
    conn = FakeConn(_row("stopped"))
    _install(monkeypatch, conn)
    result = _confirm(conn)
    assert result.aquifer_settlement is None
    assert conn.reservation_reads == [(TENANT, conn.row["execution_id"])]
    assert "aquifer_settlement" not in conn.events()[0]
    stored = next(args for sql, args in conn.executed if sql.startswith("UPDATE"))
    assert "aquifer_settlement" not in json.loads(stored[5])


def test_an_unactivated_reservation_gate_refuses_a_well_approval_with_403(monkeypatch):
    from api import irrigation_manual_execution as manual
    from api.irrigation_activation_gate import IrrigationActivationNotEnabled

    async def refused(*_a, **_k):
        raise IrrigationActivationNotEnabled("test", "disabled")

    conn = FakeConn(_row("recommended"))
    conn.has_well = True
    _install(monkeypatch, conn)
    monkeypatch.setattr(manual, "reserve_manual_execution", refused)
    req = route.ManualExecutionTransitionRequest(target_state="approved")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            route.transition_manual_execution_endpoint(conn.row["execution_id"], req, user=OPERATOR)
        )
    assert (exc.value.status_code, exc.value.detail) == (403, "IRR_F01_RESERVATION_NOT_ACTIVATED")
    assert conn.executed == []


@pytest.mark.parametrize(
    ("state", "target", "locks"),
    [
        ("recommended", "approved", 1),
        ("approved", "started", 1),
        ("started", "stopped", 0),
        ("approved", "cancelled", 0),
    ],
)
def test_only_an_approval_and_a_start_take_the_fields_water_source_lock(
    monkeypatch, state, target, locks
):
    """And both are refused at once when it is held; a stop and a cancel do not even look."""
    for free in (True, False):
        conn = FakeConn(_row(state))
        conn.source_lock_free = free
        _install(monkeypatch, conn)
        req = route.ManualExecutionTransitionRequest(target_state=target)
        call = route.transition_manual_execution_endpoint(
            conn.row["execution_id"], req, user=OPERATOR
        )
        if free or not locks:
            assert asyncio.run(call)["state"] == target
        else:
            with pytest.raises(HTTPException) as exc:
                asyncio.run(call)
            assert exc.value.status_code == 503
            assert exc.value.detail["reason_code"] == "write_in_progress"
            assert conn.executed == []
        assert conn.source_locks == [f"field-water-source:{TENANT}:fld-1"] * locks


def test_an_emergency_start_cannot_be_cancelled_after_stopping(monkeypatch):
    conn = FakeConn(_row("stopped"))
    conn.emergency_reason = "frost protection, pump on site"
    _install(monkeypatch, conn)
    req = route.ManualExecutionTransitionRequest(target_state="cancelled")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            route.transition_manual_execution_endpoint(conn.row["execution_id"], req, user=OPERATOR)
        )
    assert (exc.value.status_code, exc.value.detail) == (409, "AQUIFER_MANUAL_SETTLEMENT_REQUIRED")
    assert conn.executed == [] and conn.reservation_reads == []


def test_cancelling_after_a_start_is_refused_whatever_its_reservation_state(monkeypatch):
    conn = FakeConn(_row("stopped"))
    conn.reservations = [
        {
            "reservation_id": "r-1",
            "evaluation_id": "e-1",
            "state": "cancelled",
            "shared_resource_id": "cert-fixture:aquifer",
        }
    ]
    _install(monkeypatch, conn)
    req = route.ManualExecutionTransitionRequest(target_state="cancelled")
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            route.transition_manual_execution_endpoint(conn.row["execution_id"], req, user=OPERATOR)
        )
    assert (exc.value.status_code, exc.value.detail) == (409, "AQUIFER_MANUAL_SETTLEMENT_REQUIRED")
    assert conn.executed == []


@pytest.mark.parametrize(
    "field", ["meter_end_m3", "measured_flow_m3_h", "estimated_flow_m3_h", "manual_volume_m3"]
)
@pytest.mark.parametrize("value", [float("inf"), float("-inf"), float("nan")])
def test_a_non_finite_measurement_is_refused_at_the_request_boundary(field, value):
    from pydantic import ValidationError

    now = datetime.now(UTC)
    body = {"started_at": now - timedelta(hours=2), "stopped_at": now, "completion_ratio": 1}
    if field == "meter_end_m3":
        body["meter_start_m3"] = 0
    body[field] = value
    with pytest.raises(ValidationError, match="finite"):
        route.ManualExecutionConfirmation(**body)
    # FastAPI answers a body that fails validation with 422 before the handler runs.
    with pytest.raises(ValidationError):
        route.ManualExecutionConfirmRequest.model_validate_json(
            json.dumps({"confirmation": {**body, field: "Infinity"}}, default=str)
        )
