"""Execution requests are bound to the approved plan, and stale work does not fire.

P0 review of the actuation chain (main 8216ef41d):

* ``create_execution_request`` checked only ids and states, then stored the caller's
  ``target_type``/``target_id``/``operation_type``/``command_payload`` — an approved plan for one
  operation, target and quantity could authorize any other.
* ``authorize_dispatch`` and ``claim_execution_request`` ignored the plan's ``planned_end``, and a
  queued request could be claimed at any age (a kill-switch released hours later fired it).

The tests drive the persistence functions against an in-memory fake connection (no Postgres) and
assert both the refusal reason and that nothing was written.
"""

from __future__ import annotations

import asyncio
import json
import sys
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import pytest

SERVICE_DIR = Path(__file__).resolve().parents[1]
if str(SERVICE_DIR) not in sys.path:
    sys.path.insert(0, str(SERVICE_DIR))

import persistence  # noqa: E402

from shared import water_ledger_version as ledger_versions  # noqa: E402
from shared.actuation_killswitch import sends_a_person_to_stop  # noqa: E402

pytestmark = pytest.mark.unit

TENANT = "00000000-0000-0000-0000-000000001214"
NOW = datetime.now(UTC)


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *exc):
        return False


def _plan(**overrides):
    plan = {
        "dispatch_authorization_id": "auth_1",
        "execution_plan_id": "plan_1",
        "decision_id": "dec_1",
        "decision_field_id": "f1",
        "decision_type": "irrigation",
        "decision_value": "{}",
        "status": "authorized",
        "plan_state": "planned",
        "review_state": "approved",
        "plan_operation_type": "irrigation",
        "target_zone_ids": [],
        "required_resources": [{"target_id": "valve-7"}],
        "constraints": {"max_irrigation_mm": 12.0},
        "planned_start": NOW - timedelta(minutes=5),
        "planned_end": NOW + timedelta(hours=2),
        "advice_source": {"field_id": "f1", "decision_value": {}},
    }
    plan.update(overrides)
    return plan


def _request(**overrides):
    request = SimpleNamespace(
        execution_plan_id="plan_1",
        decision_id="dec_1",
        target_type="equipment",
        target_id="valve-7",
        operation_type="irrigation",
        command_payload={
            "device_id": "valve-7",
            "command": "irrigate",
            "payload": {"field_id": "f1", "amount_mm": 10.0, "duration_sec": 600},
        },
        idempotency_key="idem_1",
    )
    for key, value in overrides.items():
        setattr(request, key, value)
    return request


class _CreateConn:
    def __init__(self, plan):
        self.plan = plan
        self.inserted: tuple | None = None
        self.outbox: list[tuple] = []

    def transaction(self):
        return _Tx()

    async def execute(self, sql, *args):
        if "decision_outbox_events" in sql:
            self.outbox.append(args)

    async def fetchrow(self, sql, *args):
        if "FROM decision_execution_requests WHERE tenant_id=$1::uuid AND idempotency_key" in sql:
            return None
        if "FROM decision_dispatch_authorizations a" in sql:
            return self.plan
        if "INSERT INTO decision_execution_requests" in sql:
            self.inserted = args
            return {
                "execution_request_id": args[0],
                "dispatch_authorization_id": args[2],
                "execution_plan_id": args[3],
                "decision_id": args[4],
                "target_type": args[5],
                "target_id": args[6],
                "operation_type": args[7],
                "status": "queued",
                "requested_by": args[11],
                "requested_at": NOW,
            }
        raise AssertionError(f"unexpected query: {sql}")

    async def fetch(self, sql, *args):
        assert "WITH proposals" in sql
        return []  # no other proposal of the day: the PostgreSQL 16 file has those

    async def fetchval(self, sql, *args):
        assert "FROM decision_execution_requests" in sql
        return False

    async def close(self):
        return None


def _create(monkeypatch, plan, request, **vouched) -> tuple[dict, _CreateConn]:
    conn = _CreateConn(plan)

    async def fake_connect():
        return conn

    monkeypatch.setattr(persistence, "_connect", fake_connect)
    result = asyncio.run(
        persistence.create_execution_request(
            tenant_id=TENANT,
            dispatch_authorization_id="auth_1",
            requested_by="operator",
            payload=request,
            **vouched,
        )
    )
    return result, conn


def test_request_covered_by_the_plan_is_queued(monkeypatch):
    result, conn = _create(monkeypatch, _plan(), _request())
    assert result["status"] == "ok" and result["execution_state"] == "queued"
    assert conn.inserted is not None and len(conn.outbox) == 1


def _command(command, *, inner=None, **outer):
    payload = {"field_id": "f1", "duration_sec": 600, **(inner or {})}
    return {"device_id": "valve-7", "command": command, "payload": payload, **outer}


_CLOSES = ["close", "close_valve", "off", "stop", "stop_irrigation"]


@pytest.mark.parametrize("operation", _CLOSES)
@pytest.mark.parametrize(
    "command",
    [
        _command("open_valve"),
        _command("irrigate"),
        _command("close_valve", inner={"cmd": "open_valve"}),
        _command("close_valve", cmd="open_valve"),
        _command(None),
    ],
    ids=["open", "irrigate", "inner-decoy", "outer-decoy", "unnamed"],
)
def test_a_plan_that_only_closes_covers_no_opening(monkeypatch, operation, command):
    plan = _plan(plan_operation_type=operation, constraints={"max_irrigation_mm": 40})
    request = _request(operation_type=operation, command_payload=command)
    result, conn = _create(monkeypatch, plan, request)
    assert result == {"status": "conflict", "reason": "closing_plan_opens_nothing"}
    assert conn.inserted is None and conn.outbox == []
    # A person sent to a valve is told by the same command.
    task = _request(operation_type=operation, target_type="task", command_payload=command)
    result, conn = _create(monkeypatch, plan, task)
    unnamed = command["command"] is None  # "go and stop the irrigation" names no command
    assert (result["status"] == "ok") is unnamed and (conn.inserted is not None) is unnamed


@pytest.mark.parametrize("operation", [*_CLOSES, "irrigation", "fertigation"])
@pytest.mark.parametrize("command", [*_CLOSES, " CLOSE_Valve "])
@pytest.mark.parametrize("target_type", ["equipment", "task"])
def test_no_plan_refuses_a_close(monkeypatch, operation, command, target_type):
    plan = _plan(plan_operation_type=operation)
    request = _request(
        operation_type=operation, target_type=target_type, command_payload=_command(command)
    )
    result, conn = _create(monkeypatch, plan, request)
    assert result["status"] == "ok" and conn.inserted is not None


@pytest.mark.parametrize(
    ("plan", "request_overrides", "reason"),
    [
        (_plan(), {"operation_type": "fertigation"}, "operation_type_mismatch"),
        (
            _plan(),
            {
                "target_id": "valve-9",
                "command_payload": {"device_id": "valve-9", "command": "open", "payload": {}},
            },
            "target_mismatch",
        ),
        (
            _plan(),
            {"command_payload": {"device_id": "valve-9", "command": "close", "payload": {}}},
            "command_target_mismatch",
        ),
        (
            _plan(required_resources=[], target_zone_ids=[]),
            {},
            "plan_target_unbound",
        ),
        (
            _plan(required_resources=[], target_zone_ids=["z1"]),
            {},
            "target_zone_mismatch",
        ),
        (
            _plan(),
            {
                "command_payload": {
                    "device_id": "valve-7",
                    "command": "irrigate",
                    "payload": {"field_id": "f1", "amount_mm": 30.0, "duration_sec": 600},
                }
            },
            "quantity_exceeds_plan",
        ),
        (
            _plan(constraints={"max_duration_minutes": 5}),
            {},
            "duration_exceeds_plan",
        ),
        (
            # NOW is the moment of collection: a window of two minutes ended in a slow run.
            _plan(constraints={}, planned_end=NOW + timedelta(minutes=25)),
            {
                "command_payload": {
                    "device_id": "valve-7",
                    "command": "irrigate",
                    "payload": {"field_id": "f1", "amount_mm": 10.0, "duration_sec": 1800},
                }
            },
            "duration_exceeds_plan_window",
        ),
        (
            _plan(),
            {
                "command_payload": {
                    "device_id": "valve-7",
                    "command": "irrigate",
                    "payload": {"field_id": "f1", "amount_mm": "lots", "duration_sec": 600},
                }
            },
            "invalid_command_quantity",
        ),
        (
            _plan(),
            {
                "command_payload": {
                    "device_id": "valve-7",
                    "command": "irrigate",
                    "payload": {"field_id": "f1", "amount_mm": 10.0, "duration_minutes": 10},
                }
            },
            "non_canonical_duration_field",
        ),
        (
            _plan(),
            {
                "command_payload": {
                    "device_id": "valve-7",
                    "command": "irrigate",
                    "payload": {
                        "field_id": "f1",
                        "amount_mm": 10.0,
                        "duration_sec": 600,
                        "duration_minutes": 5,
                    },
                }
            },
            "conflicting_duration_fields",
        ),
        (_plan(planned_end=NOW - timedelta(seconds=1)), {}, "plan_expired"),
    ],
)
def test_request_outside_the_plan_is_refused_and_not_written(
    monkeypatch, plan, request_overrides, reason
):
    result, conn = _create(monkeypatch, plan, _request(**request_overrides))
    assert result == {"status": "conflict", "reason": reason}
    assert conn.inserted is None and conn.outbox == []


def test_a_permitted_value_in_one_layer_does_not_mask_another(monkeypatch):
    """The adapter reads the nested payload; an allowed top-level zone must not hide it."""
    plan = _plan(target_zone_ids=["f1"])
    request = _request(
        command_payload={
            "device_id": "valve-7",
            "command": "irrigate",
            "field_id": "f1",
            "payload": {"field_id": "f2", "amount_mm": 5.0, "duration_sec": 60},
        }
    )
    result, conn = _create(monkeypatch, plan, request)
    assert result == {"status": "conflict", "reason": "target_zone_mismatch"}
    assert conn.inserted is None


def test_task_request_on_a_plan_without_targets_is_still_allowed(monkeypatch):
    """Human tasks carry no device; the equipment-only target rule must not break them."""
    plan = _plan(required_resources=[], constraints={}, planned_end=None)
    request = _request(
        target_type="task", target_id="task-provider", command_payload={"minutes": 20}
    )
    result, _ = _create(monkeypatch, plan, request)
    assert result["status"] == "ok"


# ── authorize_dispatch: an expired plan cannot be authorized ──────────────────────────────


class _AuthorizeConn:
    def __init__(self, planned_end):
        self.source = {
            "execution_plan_id": "plan_1",
            "decision_id": "dec_1",
            "review_id": "rev_1",
            "saved_review_id": "rev_1",
            "review_action": "approve",
            "candidate_lineage_id": "lin_1",
            "current_lineage": "lin_1",
            "reviewed_lineage": "lin_1",
            "plan_version": None,
            "current_version": None,
            "reviewed_version": None,
            "plan_state": "planned",
            "planned_end": planned_end,
            "review_state": "approved",
            "new_state": "approved",
            "advice_source": {"field_id": "f1", "decision_value": {}},
        }
        self.inserted = False

    def transaction(self):
        return _Tx()

    async def execute(self, sql, *args):
        return None

    async def fetchrow(self, sql, *args):
        if "FROM decision_dispatch_authorizations" in sql and "idempotency_key=$2" in sql:
            return None
        if "FROM decision_execution_plans p" in sql:
            return self.source
        if "INSERT INTO decision_dispatch_authorizations" in sql:
            self.inserted = True
            return None
        raise AssertionError(f"unexpected query: {sql}")

    async def close(self):
        return None


def test_authorize_dispatch_refuses_an_expired_plan(monkeypatch):
    conn = _AuthorizeConn(NOW - timedelta(minutes=1))

    async def fake_connect():
        return conn

    monkeypatch.setattr(persistence, "_connect", fake_connect)
    result = asyncio.run(
        persistence.authorize_dispatch(
            tenant_id=TENANT,
            execution_plan_id="plan_1",
            decision_id="dec_1",
            review_id="rev_1",
            candidate_lineage_id="lin_1",
            idempotency_key="idem_a",
            authorized_by="operator",
            payload=SimpleNamespace(
                expected_plan_state="planned",
                policy_version="p1",
                weather_snapshot_id="w1",
                resource_snapshot_id="r1",
                authorization_reason="ok",
            ),
        )
    )
    assert result == {"status": "conflict", "reason": "plan_expired"}
    assert conn.inserted is False


# ── claim_execution_request: stale queued work does not fire on release ───────────────────


class _ClaimConn:
    def __init__(self, *, requested_at, planned_end, plan_exists=True, planned_start=None):
        self.request = {
            "execution_request_id": "exec_1",
            "dispatch_authorization_id": "auth_1",
            "execution_plan_id": "plan_1",
            "status": "queued",
            "target_type": "equipment",
            "command_payload": {"command": "close"},
            "requested_at": requested_at,
        }
        self.plan = (
            {
                "planned_start": planned_start,
                "planned_end": planned_end,
                "plan_operation_type": "irrigation",
                "target_zone_ids": "[]",
            }
            if plan_exists
            else None
        )
        self.claimed = False
        self.updated = False

    def transaction(self):
        return _Tx()

    async def execute(self, sql, *args):
        if "UPDATE decision_execution_requests" in sql:
            self.updated = True

    async def fetchrow(self, sql, *args):
        if "FROM decision_execution_delivery_attempts" in sql:
            return None
        if "FROM decision_execution_requests" in sql:
            return self.request
        if "FROM decision_execution_plans" in sql:
            return self.plan
        if "INSERT INTO decision_execution_delivery_attempts" in sql:
            self.claimed = True
            return {
                "delivery_attempt_id": args[0],
                "execution_request_id": args[2],
                "adapter_id": args[3],
                "adapter_kind": args[4],
                "claimed_at": NOW,
            }
        raise AssertionError(f"unexpected query: {sql}")

    async def close(self):
        return None


def _claim(monkeypatch, conn) -> dict:
    async def fake_connect():
        return conn

    monkeypatch.setattr(persistence, "_connect", fake_connect)
    return asyncio.run(
        persistence.claim_execution_request(
            tenant_id=TENANT,
            execution_request_id="exec_1",
            adapter_id="actuator-service",
            adapter_kind="equipment",
            delivery_token="tok",
        )
    )


def test_fresh_request_on_a_live_plan_is_claimed(monkeypatch):
    conn = _ClaimConn(requested_at=NOW - timedelta(minutes=1), planned_end=NOW + timedelta(hours=1))
    result = _claim(monkeypatch, conn)
    assert result["status"] == "ok" and conn.claimed and conn.updated
    assert result["dispatch_authorization_id"] == "auth_1"


@pytest.mark.parametrize("elapsed", [15, 60, 61])
def test_the_final_close_read_consumes_the_advice_window(monkeypatch, elapsed):
    import live_claim

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return instant

    instant = Clock.fromtimestamp(NOW.timestamp(), UTC)
    conn = _ClaimConn(requested_at=instant, planned_end=instant + timedelta(hours=1))
    conn.request.update(
        tenant_id=TENANT,
        target_id="valve-7",
        command_payload={"command": "open_valve", "payload": {"duration_sec": 30}},
        advice_valid_until=instant + timedelta(seconds=60),
    )
    conn.plan["advice_source"] = {"field_id": "f1", "decision_value": {}}

    async def close_read(sql, *_args):
        nonlocal instant
        assert "SELECT max(r.requested_at)" in sql
        instant += timedelta(seconds=elapsed)
        return None

    async def allowed(*_args, **_kwargs):
        return None

    monkeypatch.setattr(persistence, "datetime", Clock)
    monkeypatch.setattr(live_claim, "refusal", allowed)
    conn.fetchval = close_read
    answer = _claim(monkeypatch, conn)
    if elapsed < 60:
        assert answer["plan_window_remaining_s"] == 60 - elapsed
        assert conn.claimed and conn.updated
    else:
        assert answer == {"status": "conflict", "reason": "advice_older_than_farm_limit"}
        assert not conn.claimed and not conn.updated


@pytest.mark.parametrize("command,claimed", [("open", False), ("close", True)])
def test_production_without_a_claim_address_opens_nothing_and_closes(monkeypatch, command, claimed):
    monkeypatch.setenv("SAHOOL_ENV", "production")
    monkeypatch.delenv("DECISION_CLAIM_PLATFORM_URL", raising=False)
    conn = _ClaimConn(requested_at=NOW - timedelta(minutes=1), planned_end=NOW + timedelta(hours=1))
    conn.request.update(tenant_id=TENANT, target_id="valve-7", command_payload={"command": command})
    conn.plan["advice_source"] = {"field_id": "f1", "decision_value": {}}

    async def no_later_close(sql, *_args):
        assert "SELECT max(r.requested_at)" in sql

    conn.fetchval = no_later_close
    answer = _claim(monkeypatch, conn)
    assert conn.claimed is claimed
    if claimed:
        assert answer["status"] == "ok"
    else:
        assert answer == {"status": "conflict", "reason": "claim_authority_unavailable"}


def test_an_opening_is_not_claimed_on_advice_no_longer_accepted(monkeypatch):
    import live_claim

    async def allowed(*_args, **_kwargs):
        return None

    async def no_later_close(sql, *_args):
        assert "SELECT max(r.requested_at)" in sql

    refused = {"status": "conflict", "reason": "advice_receipt_expired"}
    monkeypatch.setattr(live_claim, "refusal", allowed)
    monkeypatch.setattr(persistence, "_stored_advice_refusal", lambda *_a, **_k: refused)
    conn = _ClaimConn(requested_at=NOW - timedelta(minutes=1), planned_end=NOW + timedelta(hours=1))
    conn.request.update(tenant_id=TENANT, target_id="valve-7", command_payload={"command": "open"})
    conn.plan["advice_source"] = {"field_id": "f1", "decision_value": {}}
    conn.fetchval = no_later_close
    assert _claim(monkeypatch, conn) == refused
    assert not conn.claimed and not conn.updated


@pytest.mark.parametrize("forged", [None, "proof", "answer", "question", "number", "redirect"])
def test_only_the_platforms_signed_answer_grants_a_claim(monkeypatch, forged):
    import httpx
    import live_claim

    from shared.security import claim_check

    monkeypatch.setenv("DECISION_CLAIM_AUTHORITY_KEY", "k" * 40)

    def platform(request):
        if forged == "redirect" and request.url.host == "platform.invalid":
            return httpx.Response(302, headers={"Location": "http://elsewhere.invalid/"})
        question = request.headers.get("X-Tenant-Assertion", "")
        if forged == "question":
            question = "another question"
        signed = claim_check.proof(question, forged != "answer")
        # "answer": the platform's own signature of a refusal, replayed as a grant.
        proof = "proof" if forged == "proof" else signed
        allowed = 1 if forged == "number" else True
        return httpx.Response(200, json={"allowed": allowed, "proof": proof})

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx,
        "AsyncClient",
        lambda **kwargs: client(**kwargs | {"transport": httpx.MockTransport(platform)}),
    )
    asked = live_claim._query("http://platform.invalid", TENANT, "f1", {"requested_by": "33"})
    if forged == "redirect":
        # The signed question goes to the named address only.
        with pytest.raises(httpx.HTTPStatusError):
            asyncio.run(asked)
    elif forged:
        with pytest.raises(ValueError, match="invalid claim response"):
            asyncio.run(asked)
    else:
        assert asyncio.run(asked) is True


_TASK = {
    "tenant_id": TENANT,
    "execution_request_id": "exec_1",
    "dispatch_authorization_id": "auth_1",
    "execution_plan_id": "plan_1",
    "decision_id": "dec_1",
    "requested_by": "33",
    "target_type": "task",
    "target_id": "crew-1",
}


_SOURCE = {"target_id": "crew-1", "season_id": "s1"}


class _Actors:
    async def fetchrow(self, *_args):
        return {"reviewed_by": "11", "authorized_by": "22"}


@pytest.mark.parametrize(
    ("changed", "value", "refused"),
    [
        # Evidence with no named source: nothing to compare the task with.
        ({}, {"dispatch_evidence": {"weather": 1}}, "task_source_missing"),
        # A request for another target than the reviewed one, or not a task at all.
        ({"target_id": "crew-2"}, {"task_source": _SOURCE}, "task_source_mismatch"),
        ({"target_type": "equipment"}, {"task_source": _SOURCE}, "task_source_mismatch"),
        ({}, {"task_source": _SOURCE | {"season_id": "s2"}}, "task_source_mismatch"),
        # A first opening asked for by no person has nobody whose grant could be checked.
        ({"requested_by": "system-scheduler"}, {}, "claim_authority_denied"),
    ],
)
def test_a_task_is_not_claimed_without_its_own_reviewed_source(
    monkeypatch, changed, value, refused
):
    import live_claim

    asked = []

    async def platform(*args):
        asked.append(args)
        return True

    monkeypatch.setattr(live_claim, "_query", platform)
    monkeypatch.setenv("DECISION_CLAIM_PLATFORM_URL", "http://platform.invalid")
    source = {
        "field_id": "f1",
        "season_id": "s1",
        "decision_type": "irrigation",
        "decision_value": {"dispatch_evidence": {"weather": 1}, **value},
    }

    def ask(request, said):
        return asyncio.run(live_claim.refusal(_Actors(), request, said, production=True))

    assert ask(_TASK | changed, source) == refused
    assert asked == []
    source["decision_value"]["task_source"] = _SOURCE
    assert ask(_TASK, source) is None and len(asked) == 1


def test_a_short_claim_key_signs_nothing(monkeypatch):
    from shared.security import claim_check

    monkeypatch.setenv("DECISION_CLAIM_AUTHORITY_KEY", "k" * 31)
    with pytest.raises(ValueError, match="claim authority key unavailable"):
        claim_check.proof("question", True)


def test_request_older_than_the_max_age_is_not_claimed(monkeypatch):
    monkeypatch.setenv("DECISION_EXECUTION_REQUEST_MAX_AGE_S", "600")
    conn = _ClaimConn(requested_at=NOW - timedelta(minutes=11), planned_end=None)
    result = _claim(monkeypatch, conn)
    assert result == {"status": "conflict", "reason": "execution_request_expired"}
    assert not conn.claimed and not conn.updated


def test_default_max_age_is_one_hour(monkeypatch):
    monkeypatch.delenv("DECISION_EXECUTION_REQUEST_MAX_AGE_S", raising=False)
    conn = _ClaimConn(requested_at=NOW - timedelta(hours=1, minutes=1), planned_end=None)
    assert _claim(monkeypatch, conn)["reason"] == "execution_request_expired"


@pytest.mark.parametrize("bad", ["", "abc", "0", "-5", "nan", "inf"])
def test_unusable_max_age_falls_back_to_the_default(monkeypatch, bad):
    monkeypatch.setenv("DECISION_EXECUTION_REQUEST_MAX_AGE_S", bad)
    assert (
        persistence._execution_request_max_age_s()
        == persistence.EXECUTION_REQUEST_MAX_AGE_DEFAULT_S
    )


def test_request_on_an_expired_plan_is_not_claimed(monkeypatch):
    conn = _ClaimConn(
        requested_at=NOW - timedelta(minutes=1), planned_end=NOW - timedelta(seconds=1)
    )
    assert _claim(monkeypatch, conn) == {"status": "conflict", "reason": "plan_expired"}
    assert not conn.claimed and not conn.updated


def test_request_whose_plan_is_missing_is_not_claimed(monkeypatch):
    conn = _ClaimConn(requested_at=NOW, planned_end=None, plan_exists=False)
    assert _claim(monkeypatch, conn) == {"status": "conflict", "reason": "execution_plan_not_found"}
    assert not conn.claimed


def test_unreadable_plan_end_fails_closed():
    assert persistence._plan_expired("not-a-time", NOW) is True
    assert persistence._plan_expired(None, NOW) is False


@pytest.mark.parametrize(
    "end,over",
    [
        ("2000-01-01T00:00:00+00:00", True),
        ("2999-01-01T00:00:00+00:00", False),
        ("2999-01-01T00:00:00", True),
        ("next week", True),
        ("", True),
        (None, True),
    ],
)
def test_a_dispatch_policy_without_a_readable_end_is_over(end, over):
    policy = {
        "policy_version": "p1",
        "weather_snapshot_id": "w1",
        "resource_snapshot_id": "r1",
        "valid_until": end,
    }
    assert persistence._dispatch_policy_over({"dispatch_evidence": policy}, NOW) is over


def test_only_a_decision_with_a_dispatch_policy_can_outlive_it():
    assert persistence._dispatch_policy_over({"dispatch_evidence": None}, NOW) is True
    assert persistence._dispatch_policy_over({"action_type": "irrigation"}, NOW) is False
    assert persistence._dispatch_policy_over(None, NOW) is False


# ── `duration_sec` is canonical on equipment requests (the actuator converts nothing) ──
@pytest.mark.parametrize(
    ("layers", "reason"),
    [
        ([{"duration_sec": 600}], None),
        ([{"duration_sec": 600, "duration_minutes": 10}], None),
        ([{"duration_sec": 90}, {"duration_min": 1.5}], None),
        ([{"duration_minutes": 10}], "non_canonical_duration_field"),
        ([{"command": "open"}, {"durationMinutes": 3}], "non_canonical_duration_field"),
        ([{"duration_seconds": 60}], "non_canonical_duration_field"),
        ([{"duration_sec": 60, "duration_minutes": 10}], "conflicting_duration_fields"),
        ([{"duration_sec": 600}, {"duration_min": "10"}], "conflicting_duration_fields"),
        (
            [{"duration_sec": 60}, {"duration_sec": 600, "minutes": 10}],
            "conflicting_duration_fields",
        ),
        ([{}], None),
    ],
)
def test_equipment_duration_fields_are_canonical_or_refused(layers, reason):
    assert persistence._equipment_duration_violation(layers) == reason


def test_an_equipment_request_whose_minutes_agree_with_duration_sec_is_accepted(monkeypatch):
    request = _request(
        command_payload={
            "device_id": "valve-7",
            "command": "irrigate",
            "payload": {
                "field_id": "f1",
                "amount_mm": 10.0,
                "duration_sec": 600,
                "duration_minutes": 10,
            },
        }
    )
    result, _ = _create(monkeypatch, _plan(), request)
    assert result["status"] == "ok"


@pytest.mark.parametrize(
    "overrides, reason",
    [
        ({"field_id": "east"}, "command_field_mismatch"),
        ({"field_id": "f1", "decision_id": "other"}, "command_decision_mismatch"),
    ],
)
def test_command_cannot_override_approved_decision_scope(monkeypatch, overrides, reason):
    request = _request()
    request.command_payload["payload"].update(overrides)
    result, conn = _create(monkeypatch, _plan(), request)
    assert result["reason"] == reason
    assert conn.inserted is None and not conn.outbox


def _unbound(command):
    request = _request()
    request.command_payload = {
        "device_id": "valve-7",
        "command": command,
        "payload": {"amount_mm": 10.0, "duration_sec": 600},
    }
    return request


@pytest.mark.parametrize("command", ["irrigate", "open_valve", "OPEN", "unknown"])
def test_an_opening_command_needs_a_field_when_the_decision_names_none(monkeypatch, command):
    # Review HIGH: a decision without field_id + a device-only plan + a command without field_id
    # reached the actuator with no field, so a field-scoped kill switch could not hold it.
    result, conn = _create(monkeypatch, _plan(decision_field_id=None), _unbound(command))
    assert result["reason"] == "command_field_unbound"
    assert conn.inserted is None and not conn.outbox


def test_a_cmd_alias_cannot_hide_an_opening_command_behind_a_close_decoy(monkeypatch):
    # Re-check finding: the actuator parses `command` or `cmd`; the check read `command` only.
    request = _unbound("close")
    request.command_payload = {
        "device_id": "valve-7",
        "cmd": "open_valve",
        "payload": {"command": "close", "amount_mm": 10.0, "duration_sec": 600},
    }
    result, conn = _create(monkeypatch, _plan(decision_field_id=None), request)
    assert result["reason"] == "command_field_unbound"
    assert conn.inserted is None and not conn.outbox


@pytest.mark.parametrize("command", ["close", "close_valve", "stop"])
def test_a_safe_direction_command_without_a_field_is_still_accepted(monkeypatch, command):
    result, _conn = _create(monkeypatch, _plan(decision_field_id=None), _unbound(command))
    assert result["status"] == "ok"


def test_request_before_the_plan_window_opens_is_not_claimed(monkeypatch):
    conn = _ClaimConn(
        requested_at=NOW - timedelta(minutes=1),
        planned_start=datetime.now(UTC) + timedelta(hours=8),
        planned_end=NOW + timedelta(hours=10),
    )
    assert _claim(monkeypatch, conn) == {"status": "conflict", "reason": "plan_not_started"}
    assert not conn.claimed and not conn.updated


def test_plan_start_allows_only_clock_skew():
    now = datetime.now(UTC)
    skew = persistence.PLAN_START_SKEW_S
    assert not persistence._plan_not_started(now + timedelta(seconds=skew - 1), now)
    assert persistence._plan_not_started(now + timedelta(seconds=skew + 1), now)
    assert persistence._plan_not_started("not-a-time", now)
    assert not persistence._plan_not_started(None, now)


class _ReceiptConn:
    def __init__(self):
        self.locks: list[str] = []

    def transaction(self):
        return _Tx()

    async def execute(self, sql, *args):
        return None

    async def fetchrow(self, sql, *args):
        if "FOR UPDATE" in sql:
            table = sql.split("FROM ", 1)[1].split()[0]
            self.locks.append(table)
            if table == "decision_execution_requests":
                return {"status": "delivering"}
            return {
                "adapter_id": "actuator-service",
                "delivery_token_hash": persistence._delivery_token_hash("tok"),
                "receipt_id": None,
            }
        if "UPDATE decision_execution_delivery_attempts" in sql:
            return {"received_at": NOW}
        raise AssertionError(f"unexpected query: {sql}")

    async def close(self):
        return None


def test_receipt_locks_the_request_before_the_attempt_like_the_claim(monkeypatch):
    conn = _ReceiptConn()

    async def fake_connect():
        return conn

    monkeypatch.setattr(persistence, "_connect", fake_connect)
    result = asyncio.run(
        persistence.record_execution_receipt(
            tenant_id=TENANT,
            execution_request_id="exec_1",
            adapter_id="actuator-service",
            delivery_token="tok",
            receipt_id="rcpt_1",
            receipt_status="accepted",
            receipt_payload={},
        )
    )
    assert result["status"] == "ok"
    assert conn.locks == ["decision_execution_requests", "decision_execution_delivery_attempts"]


# ── the device id reaches the actuator as it is written ──
@pytest.mark.parametrize("name", ["valve-7 ", " valve-7", "valve-7\n", "valve-7\u00a0"])
@pytest.mark.parametrize("where", ["target", "command", "nested", "alias"])
@pytest.mark.parametrize("command", ["irrigate", "close"])
def test_a_padded_device_id_is_refused_at_creation(monkeypatch, name, where, command):
    """It was accepted here (compared after ``strip``) and then refused by the actuator for good:
    its registry has no device with that id. A CLOSE that can never be delivered is no safer."""
    request = _request()
    request.command_payload["command"] = command
    if where == "target":
        request.target_id = name
    elif where == "command":
        request.command_payload["device_id"] = name
    elif where == "nested":
        request.command_payload["payload"]["device_id"] = name
    else:
        request.command_payload["device"] = name
    result, conn = _create(monkeypatch, _plan(), request)
    assert result == {"status": "conflict", "reason": "device_id_not_canonical"}
    assert conn.inserted is None and not conn.outbox


# ── one duration, whichever layer names it ──
@pytest.mark.parametrize(
    ("outer", "inner", "reason"),
    [
        (600, 600, None),
        (None, 600, None),
        (900, 600, "conflicting_duration_fields"),
        (60, 600, "conflicting_duration_fields"),
        (True, 1, "conflicting_duration_fields"),
        ("600", 600, "conflicting_duration_fields"),
        (600, None, "open_command_requires_duration_sec"),
    ],
)
def test_an_outer_duration_must_equal_the_one_the_actuator_reads(monkeypatch, outer, inner, reason):
    """The actuator reads the nested ``duration_sec`` alone. A different one beside the command
    would be approved and never run."""
    request = _request()
    request.command_payload.pop("duration_sec", None)
    if outer is not None:
        request.command_payload["duration_sec"] = outer
    request.command_payload["payload"]["duration_sec"] = inner
    if inner is None:
        del request.command_payload["payload"]["duration_sec"]
    layers = [request.command_payload, request.command_payload["payload"]]
    assert persistence._equipment_open_duration_violation(layers) == reason
    result, conn = _create(monkeypatch, _plan(), request)
    assert result.get("reason") == reason
    assert (conn.inserted is None) is (reason is not None)


def test_a_claim_says_how_much_of_the_plan_window_is_left(monkeypatch):
    """The adapter refuses an OPEN that would outlast the window; it has no other way to know."""
    conn = _ClaimConn(requested_at=NOW, planned_end=datetime.now(UTC) + timedelta(seconds=300))
    left = _claim(monkeypatch, conn)["plan_window_remaining_s"]
    assert 290 < left <= 300
    assert (
        _claim(monkeypatch, _ClaimConn(requested_at=NOW, planned_end=None))[
            "plan_window_remaining_s"
        ]
        is None
    )


# ── a depth read from the water ledger, which this service cannot read ──────────────────────
_VERSION = ledger_versions.ledger_version(
    tenant_id=TENANT,
    field_id="f1",
    ledger_date="2026-12-26",
    applied_water_status="recorded",
    row={"depletion_mm": 60.0, "deficit_mm": 10.0, "taw_mm": 120.0, "raw_mm": 50.0},
)


@pytest.mark.parametrize(
    "marks",
    [
        {"decision_type": "irrigation_deficit"},
        {"decision_type": " Irrigation_Deficit "},
        {"decision_id": "wtrdec_1"},
        {"decision_value": {"source_type": "water_ledger"}},
        {"decision_value": {"candidate_lineage_id": "wtrlin_1"}},
    ],
)
def test_a_ledger_depth_is_requested_only_with_the_platforms_word(monkeypatch, marks):
    value = {**marks.get("decision_value", {}), ledger_versions.KEY: _VERSION}
    plan = _plan(
        **{**marks, "decision_value": json.dumps(value)},
        constraints={"max_irrigation_mm": 10.0},
    )
    request = _request(decision_id=plan["decision_id"])
    for said in (None, "", "0" * 64):
        result, conn = _create(monkeypatch, plan, request, ledger_version=said)
        assert result == {"status": "conflict", "reason": "water_ledger_check_required"}
        assert conn.inserted is None and conn.outbox == []
    result, conn = _create(monkeypatch, plan, request, ledger_version=_VERSION["digest"])
    assert result["status"] == "ok" and conn.inserted is not None


@pytest.mark.parametrize(
    "kept",
    [
        None,
        "text",
        {**_VERSION, "digest": "0" * 64},
        {**_VERSION, "figures": {**_VERSION["figures"], "deficit_mm": 40.0}},
        {**_VERSION, "schema": "water-ledger-version/v0"},
    ],
)
def test_no_word_covers_a_decision_whose_own_version_cannot_be_read(monkeypatch, kept):
    plan = _plan(
        decision_type="irrigation_deficit",
        decision_value=json.dumps({"source_type": "water_ledger", ledger_versions.KEY: kept}),
    )
    for said in (None, "0" * 64, _VERSION["digest"]):
        result, conn = _create(monkeypatch, plan, _request(), ledger_version=said)
        assert result["reason"] == "water_ledger_check_required" and conn.inserted is None


def test_closing_the_valve_of_a_ledger_decision_needs_no_word(monkeypatch):
    plan = _plan(decision_type="irrigation_deficit")
    command = {"device_id": "valve-7", "command": "close", "payload": {"field_id": "f1"}}
    result, conn = _create(monkeypatch, plan, _request(command_payload=command))
    assert result["status"] == "ok" and conn.inserted is not None


@pytest.mark.parametrize(
    ("name", "argument"),
    [
        (ledger_versions.KEY, "ledger_version"),
        ("advice_field_unchanged", "field_unchanged"),
        ("advice_valid_until", "advice_valid_until"),
    ],
)
def test_the_route_takes_no_word_that_is_not_signed(monkeypatch, name, argument):
    """The bearer alone says who calls, not that the platform has just looked."""
    from urllib.parse import unquote

    import main
    from fastapi.testclient import TestClient

    from shared.security.tenant_assertion_headers import tenant_assertion_headers

    key, said = "k" * 32, []
    word, other = "word-1", "word-2"
    if argument == "advice_valid_until":  # a moment, and one a day later
        word, other = "2026-12-29T10%3A00%3A00Z", "2026-12-30T10%3A00%3A00Z"

    async def create(**kwargs):
        said.append(kwargs)
        return {"status": "ok"}

    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", key)
    monkeypatch.setattr(main, "create_execution_request", create)
    monkeypatch.setattr(main, "sor_enabled", lambda: True)
    path = f"/v1/dispatch-authorizations/auth_1/execute?{name}={word}"
    body = {
        "dispatch_authorization_id": "auth_1",
        "execution_plan_id": "plan_1",
        "decision_id": "dec_1",
        "target_type": "equipment",
        "target_id": "valve-7",
        "operation_type": "irrigation",
        "idempotency_key": "idem-1",
        "command_payload": {"device_id": "valve-7", "command": "irrigate"},
    }
    sent = {
        "Authorization": f"Bearer {key}",
        "X-Tenant-Id": TENANT,
        "X-Requested-By": "u1",
    }

    def signed(signed_path):
        return sent | tenant_assertion_headers(
            key=key,
            key_id="current",
            service=ledger_versions.SERVICE,
            tenant_id=TENANT,
            method="POST",
            path=signed_path,
        )

    client = TestClient(main.app)
    for headers in (sent, signed(path.replace(word, other))):
        refused = client.post(path, json=body, headers=headers)
        assert refused.status_code == 403, refused.text
        assert refused.json()["detail"].endswith("_check_invalid")
    assert said == []
    accepted = client.post(path, json=body, headers=signed(path))
    assert accepted.status_code == 200, accepted.text
    assert [str(call[argument]) for call in said] == [
        unquote(word).replace("T", " ").replace("Z", "+00:00")
    ]


@pytest.mark.parametrize(
    ("said", "status"),
    [
        ("2026-12-29T10:00:00+00:00", 200),
        ("2026-12-29T13:00:00+03:00", 200),
        ("2026-12-29T10:00:00", 403),  # of which clock?
        ("tomorrow", 403),
        ("", 403),
    ],
)
def test_the_farms_end_is_taken_as_a_moment_or_not_at_all(monkeypatch, said, status):
    """A signed word that is no moment is refused: it is not taken for a farm without a limit."""
    from urllib.parse import urlencode

    import main
    from fastapi.testclient import TestClient

    from shared.security.tenant_assertion_headers import tenant_assertion_headers

    key, taken = "k" * 32, []

    async def create(**kwargs):
        taken.append(kwargs["advice_valid_until"])
        return {"status": "ok"}

    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", key)
    monkeypatch.setattr(main, "create_execution_request", create)
    monkeypatch.setattr(main, "sor_enabled", lambda: True)
    path = f"/v1/dispatch-authorizations/auth_1/execute?{urlencode({'advice_valid_until': said})}"
    body = {
        "dispatch_authorization_id": "auth_1",
        "execution_plan_id": "plan_1",
        "decision_id": "dec_1",
        "target_type": "equipment",
        "target_id": "valve-7",
        "operation_type": "irrigation",
        "idempotency_key": "idem-1",
        "command_payload": {"device_id": "valve-7", "command": "irrigate"},
    }
    headers = {
        "Authorization": f"Bearer {key}",
        "X-Tenant-Id": TENANT,
        "X-Requested-By": "u1",
    } | tenant_assertion_headers(
        key=key,
        key_id="current",
        service=ledger_versions.SERVICE,
        tenant_id=TENANT,
        method="POST",
        path=path,
    )
    answer = TestClient(main.app).post(path, json=body, headers=headers)
    assert answer.status_code == status, answer.text
    assert taken == ([datetime(2026, 12, 29, 10, tzinfo=UTC)] if status == 200 else [])


@pytest.mark.parametrize(
    ("field", "vouched", "asked"),
    [("f1", None, True), ("f1", "another", True), ("f1", "ev-1", False), (None, None, False)],
)
def test_the_field_is_asked_about_until_it_is_vouched_for(field, vouched, asked):
    """Advice about a whole farm names no field, so there is none to look at."""
    from shared.ai.advice_audit_receipt import FIELD_UNCHECKED, RECEIPT_KEY

    source = {"field_id": field, "decision_value": {RECEIPT_KEY: {"event_id": "ev-1"}}}
    question = persistence._advice_field_question(
        source, plan_operation="irrigation", vouched=vouched
    )
    assert (question is not None) is asked
    if asked:
        assert question["reason"] == FIELD_UNCHECKED
        assert question["question"] == {
            "receipt_id": "ev-1",
            "field_id": "f1",
            # What is done, for the age the farm allows its advice (ADR-0064).
            "operations": [{"operation_type": "irrigation"}],
        }


@pytest.mark.parametrize(
    ("record", "asks", "operations"),
    [
        ({"decision_type": "soil"}, {"plan_operation": "sampling"}, ["sampling", "soil"]),
        # A task that tells a person to open is an irrigation, whatever its plan is called.
        (
            {},
            {
                "plan_operation": "inspection",
                "target_type": "farmops_task",
                "layers": [{"command": "open_valve"}],
            },
            ["inspection", "irrigation"],
        ),
        ({}, {"plan_operation": ""}, ["unnamed"]),
    ],
)
def test_the_question_names_everything_that_is_being_done(record, asks, operations):
    from shared.ai.advice_audit_receipt import RECEIPT_KEY

    source = {"field_id": "f1", "decision_value": {RECEIPT_KEY: {"event_id": "ev-1"}}} | record
    question = persistence._advice_field_question(source, vouched=None, **asks)["question"]
    said = [value for entry in question["operations"] for value in entry.values()]
    assert said == operations


@pytest.mark.parametrize(
    ("target", "told", "held"),
    [
        ("task", {"command": "close_valve"}, False),
        ("task", {"command": "stop_irrigation"}, False),
        ("task", {"command": "open_valve"}, True),
        ("task", {"note": "look at the pump"}, True),
        ("robot", {"command": "close_valve"}, True),  # only a person is sent to stop
        # The plan asks for its own zone to be repeated, whatever that is called.
        ("task", {"command": "close_valve", "zone_id": "القطعة الشمالية"}, False),
        ("task", {"command": "close_valve", "zone_id": "valve 3, open it first"}, True),
        ("task", {"command": "open_valve", "zone_id": "القطعة الشمالية"}, True),
    ],
)
def test_no_work_is_named_for_a_person_who_is_sent_to_stop(target, told, held):
    """ADR-0064: a farm's age of advice never holds a stop, whatever plan it stands under."""
    from shared.ai.advice_audit_receipt import RECEIPT_KEY

    source = {
        "field_id": "f1",
        "decision_type": "irrigation",
        "decision_value": {RECEIPT_KEY: {"event_id": "ev-1"}},
    }
    question = persistence._advice_field_question(
        source,
        vouched=None,
        plan_operation="irrigation",
        target_type=target,
        layers=[told],
        plan_zones='["القطعة الشمالية"]',
    )["question"]
    assert bool(question["operations"]) is held


@pytest.mark.parametrize("stop", ["close_valve", "stop_irrigation"])
def test_a_plan_to_stop_is_asked_nothing_of_its_advice(stop):
    from shared.ai.advice_audit_receipt import RECEIPT_KEY

    source = {"field_id": "f1", "decision_value": {RECEIPT_KEY: {"event_id": "ev-1"}}}
    assert persistence._advice_field_question(source, plan_operation=stop, vouched=None) is None


@pytest.mark.parametrize(
    ("name", "check"),
    [
        (ledger_versions.KEY, "water_ledger_check"),
        ("advice_field_unchanged", "advice_field_check"),
    ],
)
def test_a_word_signed_with_a_short_credential_is_no_word(monkeypatch, name, check):
    """Neither accepted nor taken for a request that names nothing."""
    import main
    from fastapi import HTTPException
    from starlette.requests import Request

    query = f"{name}={_VERSION['digest']}".encode()
    scope = {"type": "http", "method": "POST", "path": "/", "query_string": query, "headers": []}
    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", "k" * 31)
    with pytest.raises(HTTPException) as refused:
        main._vouched(Request(scope), TENANT, name, check)
    assert (refused.value.status_code, refused.value.detail) == (503, f"{check}_unavailable")
    # A long enough one, and nothing signed with it.
    monkeypatch.setenv("DECISION_SERVICE_AUTH_TOKEN", "k" * 32)
    with pytest.raises(HTTPException) as refused:
        main._vouched(Request(scope), TENANT, name, check)
    assert (refused.value.status_code, refused.value.detail) == (403, f"{check}_invalid")


@pytest.mark.parametrize(
    ("constraints", "reason"),
    [
        ({}, ledger_versions.PLAN_DEPTH_UNPROVEN),
        ({"max_irrigation_mm": 11.0}, ledger_versions.PLAN_DEPTH_EXCEEDS_DEFICIT),
        ({"max_irrigation_mm": 10.0}, None),
        # Either name is a limit, and the tighter of the two is the plan's.
        ({"max_amount_mm": 11.0}, ledger_versions.PLAN_DEPTH_EXCEEDS_DEFICIT),
        ({"max_irrigation_mm": 10.0, "max_amount_mm": 500.0}, None),
        ({"max_irrigation_mm": 500.0, "max_amount_mm": 10.0}, None),
        (
            {"max_irrigation_mm": 11.0, "max_amount_mm": 500.0},
            ledger_versions.PLAN_DEPTH_EXCEEDS_DEFICIT,
        ),
    ],
)
def test_ledger_plan_cannot_grant_more_than_its_version(constraints, reason):
    decision = {
        "decision_id": "wtrdec_1",
        "decision_type": "irrigation_deficit",
        "decision_value": json.dumps({ledger_versions.KEY: _VERSION}),
    }
    assert (
        persistence._plan_operation_violation(
            decision, "irrigation", SimpleNamespace(constraints=constraints)
        )
        == reason
    )


@pytest.mark.parametrize("operation", ["close", "close_valve", "stop", " Stop_Irrigation "])
def test_a_plan_to_stop_is_asked_for_no_depth(operation):
    decision = {
        "decision_id": "wtrdec_1",
        "decision_type": "irrigation_deficit",
        "decision_value": json.dumps({ledger_versions.KEY: _VERSION}),
    }
    plan = SimpleNamespace(constraints={})
    assert persistence._plan_operation_violation(decision, operation, plan) is None


@pytest.mark.parametrize(
    ("constraints", "reason"),
    [
        ({}, ledger_versions.PLAN_DEPTH_UNPROVEN),
        ({"max_irrigation_mm": 11.0}, ledger_versions.PLAN_DEPTH_EXCEEDS_DEFICIT),
    ],
)
def test_legacy_ledger_plan_needs_depth_bound_before_open_not_close(
    monkeypatch, constraints, reason
):
    plan = _plan(
        decision_type="irrigation_deficit",
        decision_value=json.dumps({ledger_versions.KEY: _VERSION}),
        constraints=constraints,
    )
    command = {
        "device_id": "valve-7",
        "command": "open",
        "payload": {"field_id": "f1", "duration_sec": 60},
    }
    result, conn = _create(
        monkeypatch, plan, _request(command_payload=command), ledger_version=_VERSION["digest"]
    )
    assert result == {"status": "conflict", "reason": reason}
    assert conn.inserted is None and conn.outbox == []
    command["command"] = "close"
    del command["payload"]["duration_sec"]
    result, conn = _create(monkeypatch, plan, _request(command_payload=command))
    assert result["status"] == "ok" and conn.inserted is not None


_BESIDE = {
    "device_id": "valve-7",
    "device": "valve-7",
    "valve_id": "صمّام-7",
    "field_id": "f1",
    "zone_id": "z-1",
    "decision_id": "dec_1",
    "execution_plan_id": "plan_1",
    "dispatch_authorization_id": "auth_1",
}
_STOP_TASKS = [
    {},
    _command("close"),
    {"action": " STOP "},
    {**_BESIDE, "payload": {"field_id": "f1", "amount_mm": None}},
    {"payload": {"payload": {"cmd": "stop_irrigation"}}},
]
#: What nobody here can tell from an opening: words, a quantity, a list, a key it does not know.
_SAYS_MORE = [
    {"instructions": "open valve 3 for two hours"},
    {"instruction": "go and stop"},
    {"command": "close", "note": "open"},
    {"command": "close", "target_id": "valve-4"},
    {"amount_mm": 1},
    {"duration_sec": 60},
    {"command": "close", "payload": {"amount_mm": 1}},
    # Water in cubic metres is an amount as millimetres are: a stop has none.
    {"command": "close", "volume_m3": 5},
    {"command": "close", "payload": {"volume_m3": 5}},
    {"command": ""},
    {"valve_id": "valve-7, open it first"},
    {"command": "close", "Note": 3},
    {"field_id": ["open"]},
    {"payload": ["open valve 3"]},
]
#: Openings, named where a person reads them.
_TOLD_TO_OPEN = [
    {"command": "open_valve"},
    {"cmd": "open"},
    {"action": "open_valve"},
    {" Action ": "open_valve"},
    {"command": "close", "action": "open_valve"},
    {"command": "close", "payload": {"cmd": "open"}},
    {"payload": {"payload": {"command": "open"}}},
    {"steps": [{"command": "close"}, {"action": "open_valve"}]},
    {"command": ["close", "open"]},
    # An object or a list is no word for a stop, whatever is in it.
    *({"command": told} for told in ({"open_valve": 3}, {"name": "close"}, ["close"], {}, [])),
    {"payload": {"action": {"name": "open_valve"}}},
]


@pytest.mark.parametrize("operation", _CLOSES)
@pytest.mark.parametrize("command", _STOP_TASKS)
def test_a_person_is_sent_to_stop_without_asking_the_ledger(monkeypatch, operation, command):
    ledger = {
        "decision_type": "irrigation_deficit",
        "decision_value": json.dumps({ledger_versions.KEY: _VERSION}),
        "constraints": {},
    }
    task = {"target_type": "task", "command_payload": command}
    plan = _plan(**ledger, plan_operation_type=operation)
    result, conn = _create(monkeypatch, plan, _request(**task, operation_type=operation))
    assert result["status"] == "ok" and conn.inserted is not None
    # The same words under a plan to irrigate are read whole, and wait for the ledger.
    result, conn = _create(monkeypatch, _plan(**ledger), _request(**task))
    assert result == {"status": "conflict", "reason": "water_ledger_check_required"}
    assert conn.inserted is None


@pytest.mark.parametrize("operation", ["stop_irrigation", " Close_Valve "])
@pytest.mark.parametrize("command", _SAYS_MORE)
def test_a_stop_that_says_more_does_not_pass_the_ledger_in_silence(monkeypatch, operation, command):
    ledger = {
        "decision_type": "irrigation_deficit",
        "decision_value": json.dumps({ledger_versions.KEY: _VERSION}),
        "constraints": {},
        "plan_operation_type": operation,
    }
    task = _request(
        target_type="task", command_payload=command, operation_type=operation.strip().lower()
    )
    result, conn = _create(monkeypatch, _plan(**ledger), task)
    assert result == {"status": "conflict", "reason": "water_ledger_stop_task_says_more"}
    assert conn.inserted is None
    # Where no ledger is asked, a stop with a word beside it is still sent.
    result, conn = _create(monkeypatch, _plan(plan_operation_type=operation), task)
    assert result["status"] == "ok" and conn.inserted is not None


@pytest.mark.parametrize("key", ["zone_id", "field_id"])
def test_a_stop_repeats_the_plans_name_of_the_zone_as_it_is(monkeypatch, key):
    """The plan asks for its zone by name, so a name of two words may not hold up the stop."""
    plan = {
        "decision_type": "irrigation_deficit",
        "decision_value": json.dumps({ledger_versions.KEY: _VERSION}),
        "constraints": {},
        "plan_operation_type": "stop_irrigation",
        "target_zone_ids": json.dumps(["North block"]),
    }

    def asked(**command):
        task = _request(
            target_type="task", operation_type="stop_irrigation", command_payload=command
        )
        return _create(monkeypatch, _plan(**plan), task)[0]

    assert asked(command="close", **{key: "North block"})["status"] == "ok"
    assert asked(command="close", payload={key: "North block"})["status"] == "ok"
    says_more = {"status": "conflict", "reason": "water_ledger_stop_task_says_more"}
    assert asked(command="close", zone_id="North block", valve_id="North block") == says_more
    # Spaces around a name are no word of it; the seconds are a number, or they may say anything.
    assert asked(command="close", **{key: " North block"})["status"] == "ok"
    # A zone named by its number, written as one: the plan's binding reads it as the same zone.
    plan["target_zone_ids"] = json.dumps(["7"])
    for held in ({key: 7}, {"payload": {key: 7}}):
        assert asked(command="close", **held)["status"] == "ok"
    another = {"status": "conflict", "reason": "target_zone_mismatch"}
    assert asked(command="close", **{key: 8}) == another
    for seconds, clear in ((600, True), ("600, then open it", False)):
        task = {"command": "close", "duration_sec": seconds}
        assert sends_a_person_to_stop("stop_irrigation", [], "task", [task]) is clear
    plan["target_zone_ids"] = []
    assert asked(command="close", **{key: "North block"}) == says_more


@pytest.mark.parametrize("key", ["zone_id", "field_id"])
@pytest.mark.parametrize("nested", [False, True])
def test_a_stop_may_write_the_number_of_its_zone_as_a_number(key, nested):
    """The binding to the plan reads 7 and "7" as one zone, so the stop may not wait for it."""

    def clear(value, zones):
        place = {key: value}
        task = {"command": "close_valve"} | ({"payload": place} if nested else place)
        return sends_a_person_to_stop("stop_irrigation", zones, "task", [task])

    for zones in (["7"], [7], [" 7 "], ["7", "North block"]):
        assert clear(7, zones) and clear("7", zones), zones
        assert not clear(8, zones), zones
    # Neither a yes nor a quantity is the number of a zone.
    assert not clear(True, ["True"]) and not clear(1.5, ["1.5"])
    for held in ([7], {"action": "open"}):
        assert not clear(held, [str(held)]) and not clear(held, ["7"])


@pytest.mark.parametrize("command", _TOLD_TO_OPEN)
def test_a_plan_to_stop_sends_nobody_to_open(monkeypatch, command):
    plan = _plan(plan_operation_type="stop_irrigation")
    task = _request(operation_type="stop_irrigation", target_type="task", command_payload=command)
    result, conn = _create(monkeypatch, plan, task)
    assert result == {"status": "conflict", "reason": "closing_plan_opens_nothing"}
    assert conn.inserted is None and conn.outbox == []


@pytest.mark.parametrize("command", _STOP_TASKS)
def test_a_person_sent_to_stop_is_not_the_opening_of_the_day(command):
    request = {
        "target_type": "task",
        "command_payload": json.dumps(command),
        "status": "completed",
        "receipt_status": None,
        "receipt_payload": None,
        "planned_end": None,
    }

    def counts(operation, **changed):
        row = {**request, "plan_operation_type": operation, "target_zone_ids": "[]", **changed}
        return persistence._may_have_moved_water(row, now=NOW)

    assert not counts("stop_irrigation")
    assert counts("irrigation") and counts(None)
    # An opening queued under a plan to stop before such requests were refused did open.
    opening = {"command_payload": json.dumps(_command("open_valve"))}
    assert counts("stop_irrigation", **opening)
    for hidden in (*_TOLD_TO_OPEN, *_SAYS_MORE):
        assert counts("stop_irrigation", command_payload=json.dumps(hidden))
    assert counts("stop_irrigation", **opening, target_type="equipment")
    assert counts("stop_irrigation", command_payload="{}", target_type="equipment")
