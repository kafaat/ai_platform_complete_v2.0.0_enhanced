"""Notification delivery receipts follow their state machine on a migrated PostgreSQL.

``POST /api/v1/notifications/delivery`` upserts one row per (tenant, alert_key, channel) in
``notification_delivery`` (v83, RLS + FORCE). The transition rule lives in the
``ON CONFLICT … DO UPDATE … WHERE`` clause, so PostgreSQL decides it under the row lock, not a
read-then-write in Python. The unit test next to the router
(``services/sahool-platform/tests/test_notification_delivery_transitions.py``) emulates that SQL
on a stand-in connection; this module runs the real statement and is that file's live proof:

- every (current, requested) pair: written, idempotent replay (no write, ``updated_at``
  unchanged, no event) or 409 (nothing changed);
- one ``NOTIFICATION_DELIVERED`` event per written transition, none for a replay;
- a receipt for the same alert key in another tenant never touches this tenant's row;
- a late ``sent`` racing a ``delivered`` never leaves the row behind ``delivered``.

The notification agent (``agents/notification/agent.py``) no longer writes the table (DW-01): it
claims a row through ``/internal/notifications/delivery/attempts``, sends, and reports through
the same route (claim columns: v313). Its cases run the report SQL for every pair the agent can
report, the claim's exclusion, lapse, holder and tenant checks, and the agent's real
``_deliver_channel`` wired to those routes as the restricted role.

The handler runs under a throwaway NOBYPASSRLS role created from the superuser DSN of the
shared Integration step. That step sets ``NOTIFICATION_DELIVERY_CERTIFICATION_REQUIRED=1``, so a
missing or unmigrated database fails the module instead of turning it into a green skip.
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from pathlib import Path

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.slow]

# Switch read before any import: on a certifying runner a missing dependency must fail the
# module, not importorskip it into a green skip (certification-switch-before-importorskip).
_REQUIRED = os.getenv("NOTIFICATION_DELIVERY_CERTIFICATION_REQUIRED") == "1"

try:
    import asyncpg
    import fastapi  # noqa: F401
except ImportError:
    if _REQUIRED:
        raise
    asyncpg = pytest.importorskip("asyncpg")
    pytest.importorskip("fastapi")

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
DSN = os.getenv(
    "TEST_DATABASE_URL", "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test"
)
STATUSES = ("queued", "sent", "failed", "delivered")
ALLOWED = {
    "queued": {"sent", "failed", "delivered"},
    "sent": {"failed", "delivered"},
    "failed": {"sent", "delivered"},
    "delivered": set(),
}


async def _probe() -> str:
    try:
        conn = await asyncpg.connect(DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        if await conn.fetchval("SELECT to_regclass('public.notification_delivery')") is None:
            return "schema not migrated (notification_delivery missing)"
    finally:
        await conn.close()
    return ""


_WHY = asyncio.run(_probe())


@pytest.fixture(autouse=True)
def _database_or_declared_skip():
    if _WHY:
        message = f"notification-delivery live certification has no database: {_WHY}"
        if _REQUIRED:
            pytest.fail(message, pytrace=False)
        pytest.skip(f"declared skip (not a pass): {message}")


def _platform():
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    import api.main as main
    from api.routers import notifications

    return main, notifications


def _user(tenant: str):
    from core.canonical_schemas import UserRole, UserSchema

    return UserSchema(
        user_id=f"u-{tenant[:8]}", tenant_id=tenant, role=UserRole.MANAGER, name_ar="مدير"
    )


class Live:
    """Owner connection for setup/measurement + a pool that runs as a NOBYPASSRLS role."""

    def __init__(self):
        self.tenant_a = str(uuid.uuid4())
        self.tenant_b = str(uuid.uuid4())
        self.role = f"nd_rls_{uuid.uuid4().hex[:10]}"

    async def __aenter__(self):
        self.owner = await asyncpg.connect(DSN)
        await self.owner.execute(
            f'CREATE ROLE "{self.role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
            f'GRANT USAGE ON SCHEMA public TO "{self.role}";'
            f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{self.role}";'
            f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{self.role}";'
        )
        role = self.role

        async def setup(conn):
            await conn.execute(f'SET ROLE "{role}"')

        self.pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4, setup=setup)
        return self

    async def seed(self, tenant: str, key: str, status: str, error: str | None = None):
        await self.owner.execute(
            "INSERT INTO notification_delivery (tenant_id, alert_key, channel, status, error, "
            "updated_at) VALUES ($1::uuid, $2, 'push', $3, $4, NOW() - INTERVAL '1 hour')",
            tenant,
            key,
            status,
            error,
        )

    async def row(self, tenant: str, key: str):
        return await self.owner.fetchrow(
            "SELECT delivery_id, status, error, updated_at FROM notification_delivery "
            "WHERE tenant_id = $1::uuid AND alert_key = $2 AND channel = 'push'",
            tenant,
            key,
        )

    async def events(self, delivery_id) -> list[str]:
        rows = await self.owner.fetch(
            "SELECT payload->>'status' AS status FROM events "
            "WHERE entity_type = 'notification_delivery' AND entity_id = $1 ORDER BY seq",
            str(delivery_id),
        )
        return [r["status"] for r in rows]

    async def __aexit__(self, *exc):
        try:
            for tenant in (self.tenant_a, self.tenant_b):
                await self.owner.execute(
                    "DELETE FROM notification_delivery WHERE tenant_id = $1::uuid", tenant
                )
                await self.owner.execute("SET session_replication_role = replica")
                await self.owner.execute(
                    "DELETE FROM events WHERE tenant_id::text = $1 "
                    "AND entity_type = 'notification_delivery'",
                    tenant,
                )
                await self.owner.execute("SET session_replication_role = origin")
        finally:
            await self.pool.close()
            await self.owner.execute(f'DROP OWNED BY "{self.role}"; DROP ROLE "{self.role}"')
            await self.owner.close()


def _run(coro_fn, monkeypatch):
    main, notifications = _platform()

    async def body():
        async with Live() as live:
            monkeypatch.setattr(main, "_DB_POOL", live.pool)
            await coro_fn(live, notifications)

    asyncio.run(body())


async def _post(notifications, tenant: str, key: str, status: str, error: str | None = None):
    receipt = notifications.DeliveryReceipt(
        alert_key=key, channel="push", status=status, error=error
    )
    return await notifications.upsert_notification_delivery(receipt, user=_user(tenant))


def _error_for(status: str) -> str | None:
    return "timeout" if status == "failed" else None


# ── the full transition matrix, decided by PostgreSQL ─────────────────────────


def test_every_transition_is_written_replayed_or_refused(monkeypatch):
    from fastapi import HTTPException

    async def case(live, notifications):
        outcomes = {}
        for current in STATUSES:
            for wanted in STATUSES:
                key = f"field:{current}:{wanted}"
                await live.seed(live.tenant_a, key, current, _error_for(current))
                before = await live.row(live.tenant_a, key)
                try:
                    await _post(notifications, live.tenant_a, key, wanted, _error_for(wanted))
                    answered = 200
                except HTTPException as exc:
                    answered = exc.status_code
                after = await live.row(live.tenant_a, key)
                events = await live.events(after["delivery_id"])
                if wanted in ALLOWED[current]:
                    expected = ("written", 200, wanted, [wanted])
                    got = (
                        "written" if after["updated_at"] > before["updated_at"] else "unchanged",
                        answered,
                        after["status"],
                        events,
                    )
                elif wanted == current:
                    expected = ("replay", 200, current, [])
                    got = (
                        "replay" if after["updated_at"] == before["updated_at"] else "rewritten",
                        answered,
                        after["status"],
                        events,
                    )
                else:
                    expected = ("refused", 409, current, [])
                    got = (
                        "refused" if after["updated_at"] == before["updated_at"] else "rewritten",
                        answered,
                        after["status"],
                        events,
                    )
                outcomes[(current, wanted)] = (got, expected)
        wrong = {pair: v for pair, v in outcomes.items() if v[0] != v[1]}
        assert not wrong, f"(got, expected) per transition: {wrong}"

    _run(case, monkeypatch)


def test_a_new_failure_reason_is_written_and_its_replay_is_not(monkeypatch):
    async def case(live, notifications):
        key = "field:retry:reason"
        await _post(notifications, live.tenant_a, key, "failed", "offline")
        await _post(notifications, live.tenant_a, key, "failed", "timeout")
        first = await live.row(live.tenant_a, key)
        await _post(notifications, live.tenant_a, key, "failed", "timeout")
        second = await live.row(live.tenant_a, key)
        assert first["error"] == "timeout" and second["updated_at"] == first["updated_at"]
        assert await live.events(first["delivery_id"]) == ["failed", "failed"]

    _run(case, monkeypatch)


# ── tenant isolation and a late callback racing the terminal one ─────────────


def test_the_same_alert_key_in_another_tenant_is_its_own_row(monkeypatch):
    async def case(live, notifications):
        key = "field:shared:key"
        await _post(notifications, live.tenant_a, key, "delivered")
        out_b = await _post(notifications, live.tenant_b, key, "queued")
        row_a = await live.row(live.tenant_a, key)
        row_b = await live.row(live.tenant_b, key)
        assert row_a["status"] == "delivered" and row_b["status"] == "queued"
        assert str(row_a["delivery_id"]) != out_b.delivery_id

    _run(case, monkeypatch)


def test_a_late_sent_racing_delivered_never_leaves_the_row_behind(monkeypatch):
    from fastapi import HTTPException

    async def case(live, notifications):
        finals = []
        for i in range(10):
            key = f"field:race:{i}"
            await live.seed(live.tenant_a, key, "queued")
            results = await asyncio.gather(
                _post(notifications, live.tenant_a, key, "delivered"),
                _post(notifications, live.tenant_a, key, "sent"),
                return_exceptions=True,
            )
            for r in results:
                if isinstance(r, Exception):
                    assert isinstance(r, HTTPException) and r.status_code == 409, r
            row = await live.row(live.tenant_a, key)
            finals.append(row["status"])
            assert (await live.events(row["delivery_id"]))[-1] == "delivered"
        assert set(finals) == {"delivered"}

    _run(case, monkeypatch)


def test_a_repeated_status_after_a_round_trip_is_still_its_own_event(monkeypatch):
    """emit_event dedups on the payload per day; the row version keeps real writes apart."""

    async def case(live, notifications):
        key = "field:round:trip"
        await _post(notifications, live.tenant_a, key, "failed", "timeout")
        await _post(notifications, live.tenant_a, key, "sent")
        await _post(notifications, live.tenant_a, key, "failed", "timeout")
        row = await live.row(live.tenant_a, key)
        assert await live.events(row["delivery_id"]) == ["failed", "sent", "failed"]

    _run(case, monkeypatch)


# ── DW-01: the agent no longer writes the table; the platform claims and reports for it ──
#
# Lab follow-up on #1468 left two writers obeying one rule. DW-01 leaves one writer: the agent
# calls POST /internal/notifications/delivery/attempts (claim, then report), and the claim columns (v313)
# replace the row lock it held across the provider call. These cases run the routes' real SQL
# as the restricted role, and the agent's real `_deliver_channel` wired to those routes.


def _agent():
    import importlib.util

    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    spec = importlib.util.spec_from_file_location(
        "notification_agent_live", ROOT / "agents" / "notification" / "agent.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


def _wire(agent, notifications, monkeypatch):
    """The agent's platform call goes to the route handlers in-process (signature checked
    elsewhere: tests_v9/test_internal_tenant_assertion_w0_05.py)."""
    from fastapi import HTTPException

    monkeypatch.setattr(notifications, "verify_platform_internal_tenant", lambda _r, t: t)

    async def call(tenant, action, body):
        try:
            if action == "claim":
                req = notifications.DeliveryClaimRequest(**body)
                return await notifications.claim_notification_delivery(req, None)
            req = notifications.DeliveryReportRequest(**body)
            return await notifications.report_notification_delivery(req, None)
        except HTTPException as exc:
            if exc.status_code == 409:
                raise agent.DeliveryUnavailable(str(exc.detail)) from exc
            raise

    monkeypatch.setattr(agent, "_platform_delivery_call", call)


async def _claim(notifications, tenant, key, seconds=120):
    req = notifications.DeliveryClaimRequest(
        tenant_id=tenant, alert_key=key, channel="push", claim_seconds=seconds
    )
    return await notifications.claim_notification_delivery(req, None)


async def _report(notifications, tenant, key, token, status, error=None):
    req = notifications.DeliveryReportRequest(
        tenant_id=tenant,
        alert_key=key,
        channel="push",
        claim_token=token,
        status=status,
        error=error,
    )
    return await notifications.report_notification_delivery(req, None)


def test_the_report_writes_exactly_what_the_shared_rule_allows(monkeypatch):
    """Every (current, wanted, reason) pair the agent can report: written iff the rule says so,
    and the claim is released whether or not it was written."""
    from fastapi import HTTPException

    from shared.notification_delivery_state import is_written

    async def case(live, notifications):
        monkeypatch.setattr(notifications, "verify_platform_internal_tenant", lambda _r, t: t)
        wrong = {}
        for current in ("queued", "failed"):  # the rows a claim can be taken on
            for wanted in ("sent", "failed"):
                for same_reason in (True, False):
                    stored = "provider_delivery_failed" if current == "failed" else None
                    asked = stored if same_reason else "offline"
                    asked = asked if wanted == "failed" else None
                    key = f"report:{current}:{wanted}:{same_reason}"
                    await live.seed(live.tenant_a, key, current, stored)
                    claim = await _claim(notifications, live.tenant_a, key)
                    assert claim["claimed"], claim
                    before = await live.row(live.tenant_a, key)
                    try:
                        out = await _report(
                            notifications, live.tenant_a, key, claim["claim_token"], wanted, asked
                        )
                        written = out["written"]
                    except HTTPException as exc:
                        written = None if exc.status_code == 409 else exc
                    after = await live.row(live.tenant_a, key)
                    expected = is_written(current, wanted, stored, asked)
                    free = await live.owner.fetchval(
                        "SELECT claim_token IS NULL FROM notification_delivery "
                        "WHERE tenant_id=$1::uuid AND alert_key=$2",
                        live.tenant_a,
                        key,
                    )
                    got = (
                        bool(written),
                        after["updated_at"] > before["updated_at"],
                        after["status"] == (wanted if expected else current),
                        free,
                    )
                    if got != (expected, expected, True, True):
                        wrong[(current, wanted, same_reason)] = (got, expected)
        assert not wrong, f"(written, rewritten, status ok, claim freed) per case: {wrong}"

    _run(case, monkeypatch)


def test_a_held_claim_blocks_a_second_attempt_until_it_lapses(monkeypatch):
    """The claim does what the row lock did, and a crashed holder does not block forever."""

    async def case(live, notifications):
        monkeypatch.setattr(notifications, "verify_platform_internal_tenant", lambda _r, t: t)
        key = "claim:held"
        first = await _claim(notifications, live.tenant_a, key, seconds=5)
        second = await _claim(notifications, live.tenant_a, key)
        assert first["claimed"] and not second["claimed"] and second["held"]
        # Simulate the first holder crashing: its claim lapses.
        await live.owner.execute(
            "UPDATE notification_delivery SET claimed_until = now() - interval '1 second' "
            "WHERE tenant_id=$1::uuid AND alert_key=$2",
            live.tenant_a,
            key,
        )
        third = await _claim(notifications, live.tenant_a, key)
        assert third["claimed"] and third["claim_token"] != first["claim_token"]

    _run(case, monkeypatch)


def test_two_concurrent_claims_give_one_holder(monkeypatch):
    async def case(live, notifications):
        monkeypatch.setattr(notifications, "verify_platform_internal_tenant", lambda _r, t: t)
        key = "claim:race"
        results = await asyncio.gather(
            *(_claim(notifications, live.tenant_a, key) for _ in range(4))
        )
        assert sum(1 for r in results if r["claimed"]) == 1, results

    _run(case, monkeypatch)


def test_only_the_claim_holder_can_report(monkeypatch):
    from fastapi import HTTPException

    async def case(live, notifications):
        monkeypatch.setattr(notifications, "verify_platform_internal_tenant", lambda _r, t: t)
        key = "claim:stolen"
        claim = await _claim(notifications, live.tenant_a, key)
        before = await live.row(live.tenant_a, key)
        with pytest.raises(HTTPException) as exc:
            await _report(notifications, live.tenant_a, key, str(uuid.uuid4()), "sent")
        assert (exc.value.status_code, exc.value.detail) == (
            409,
            "notification_delivery_claim_lost",
        ), exc.value.detail
        assert (await live.row(live.tenant_a, key))["status"] == before["status"] == "queued"
        # A wrong token neither writes nor frees the holder's claim.
        still = await live.owner.fetchval(
            "SELECT claim_token::text FROM notification_delivery "
            "WHERE tenant_id=$1::uuid AND alert_key=$2",
            live.tenant_a,
            key,
        )
        assert still == claim["claim_token"], "a wrong-token report released the holder's claim"
        # The tenant boundary: the same key and token in another tenant finds no claim.
        with pytest.raises(HTTPException):
            await _report(notifications, live.tenant_b, key, claim["claim_token"], "sent")

    _run(case, monkeypatch)


def test_the_report_statement_alone_refuses_a_token_that_holds_no_claim(monkeypatch):
    """Each claim layer alone: REPORT_SQL itself, without the handler's Python comparison in
    front of it, writes nothing for a wrong token, as the restricted role under RLS."""

    async def case(live, notifications):
        from api.platform_runtime import tenant_connection

        monkeypatch.setattr(notifications, "verify_platform_internal_tenant", lambda _r, t: t)
        key = "claim:sql-only"
        claim = await _claim(notifications, live.tenant_a, key)
        before = await live.row(live.tenant_a, key)
        async with tenant_connection(_user(live.tenant_a)) as conn:
            wrong = await conn.fetchrow(
                notifications.REPORT_SQL,
                live.tenant_a,
                key,
                "push",
                str(uuid.uuid4()),
                "sent",
                None,
            )
        assert wrong is None, "REPORT_SQL wrote for a token that holds no claim"
        after = await live.owner.fetchrow(
            "SELECT status, updated_at, claim_token::text AS t FROM notification_delivery "
            "WHERE tenant_id=$1::uuid AND alert_key=$2",
            live.tenant_a,
            key,
        )
        assert (after["status"], after["updated_at"], after["t"]) == (
            "queued",
            before["updated_at"],
            claim["claim_token"],
        )
        async with tenant_connection(_user(live.tenant_a)) as conn:
            right = await conn.fetchrow(
                notifications.REPORT_SQL,
                live.tenant_a,
                key,
                "push",
                claim["claim_token"],
                "sent",
                None,
            )
        assert right is not None and right["status"] == "sent"

    _run(case, monkeypatch)


def test_a_claim_token_and_its_expiry_are_set_and_cleared_together(monkeypatch):
    """v313's ck_notification_delivery_claim_pair: a token without an expiry (a claim that
    never lapses) or an expiry without a token is refused by the table, whoever writes."""

    async def case(live, notifications):
        key = "claim:pair"
        await live.seed(live.tenant_a, key, "queued")
        refused = {}
        for label, assignment in (
            ("token only", "claim_token = gen_random_uuid()"),
            ("expiry only", "claimed_until = now() + interval '1 minute'"),
        ):
            try:
                await live.owner.execute(
                    f"UPDATE notification_delivery SET {assignment} "
                    "WHERE tenant_id=$1::uuid AND alert_key=$2",
                    live.tenant_a,
                    key,
                )
                refused[label] = None
            except asyncpg.CheckViolationError as exc:
                refused[label] = exc.constraint_name
        assert refused == dict.fromkeys(refused, "ck_notification_delivery_claim_pair"), refused

    _run(case, monkeypatch)


def test_a_receipt_that_arrives_during_the_claim_wins_and_frees_the_claim(monkeypatch):
    """A `delivered` receipt (user route) lands while the agent sends; the agent's `sent` is
    refused (409) and the claim is still released, so the next attempt sees delivered."""
    from fastapi import HTTPException

    async def case(live, notifications):
        monkeypatch.setattr(notifications, "verify_platform_internal_tenant", lambda _r, t: t)
        key = "claim:late"
        claim = await _claim(notifications, live.tenant_a, key)
        await _post(notifications, live.tenant_a, key, "delivered")
        with pytest.raises(HTTPException) as exc:
            await _report(notifications, live.tenant_a, key, claim["claim_token"], "sent")
        assert exc.value.status_code == 409
        row = await live.owner.fetchrow(
            "SELECT status, claim_token FROM notification_delivery "
            "WHERE tenant_id=$1::uuid AND alert_key=$2",
            live.tenant_a,
            key,
        )
        assert row["status"] == "delivered" and row["claim_token"] is None
        again = await _claim(notifications, live.tenant_a, key)
        assert not again["claimed"] and again["status"] == "delivered"

    _run(case, monkeypatch)


def test_the_agent_repeats_a_failure_without_rewriting_and_records_a_new_reason(monkeypatch):
    """The real `_deliver_channel`, through the platform's routes, as the restricted role."""
    agent = _agent()

    async def case(live, notifications):
        _wire(agent, notifications, monkeypatch)

        async def ok():
            return True

        async def down():
            return False

        def data(event):
            return {"tenant_id": live.tenant_a, "user_id": 7, "event_id": event}

        # failed with the agent's own reason, failing again: a replay, nothing rewritten.
        same = data("same-reason")
        await live.seed(
            live.tenant_a, agent._delivery_key(same), "failed", "provider_delivery_failed"
        )
        before = await live.row(live.tenant_a, agent._delivery_key(same))
        with pytest.raises(agent.DeliveryUnavailable, match="push_delivery_failed"):
            await agent._deliver_channel(same, "push", down)
        after = await live.row(live.tenant_a, agent._delivery_key(same))
        assert after["updated_at"] == before["updated_at"], "a repeated failure rewrote the row"

        # failed with another reason (a route receipt), failing again: the new reason is written.
        other = data("other-reason")
        await live.seed(live.tenant_a, agent._delivery_key(other), "failed", "timeout")
        with pytest.raises(agent.DeliveryUnavailable):
            await agent._deliver_channel(other, "push", down)
        row = await live.row(live.tenant_a, agent._delivery_key(other))
        assert (row["status"], row["error"]) == ("failed", "provider_delivery_failed")

        # queued (a push-fallback row with its note), now sent: written, the note cleared,
        # and the written transition is an event like the route's.
        queued = data("queued-then-sent")
        await live.seed(
            live.tenant_a,
            agent._delivery_key(queued),
            "queued",
            "mobile_push_disabled_or_fcm_dormant",
        )
        await agent._deliver_channel(queued, "push", ok)
        row = await live.row(live.tenant_a, agent._delivery_key(queued))
        assert (row["status"], row["error"]) == ("sent", None)
        assert await live.events(row["delivery_id"]) == ["sent"]

        # delivered stays delivered: the provider is not called and nothing is written.
        done = data("delivered")
        await live.seed(live.tenant_a, agent._delivery_key(done), "delivered")
        before = await live.row(live.tenant_a, agent._delivery_key(done))
        called = []

        async def spy():
            called.append(1)
            return True

        await agent._deliver_channel(done, "push", spy)
        after = await live.row(live.tenant_a, agent._delivery_key(done))
        assert not called and after["updated_at"] == before["updated_at"]

        # The push fallback records a queued row with its note and sends nothing.
        fallback = data("fallback")
        await agent._deliver_channel(fallback, "push", reason="mobile_push_disabled")
        row = await live.row(live.tenant_a, agent._delivery_key(fallback))
        assert (row["status"], row["error"]) == ("queued", "mobile_push_disabled")

    _run(case, monkeypatch)


def test_a_queued_replay_of_an_agent_fallback_row_is_a_replay_not_409(monkeypatch):
    """The agent keeps a note on its queued push-fallback rows; the route cannot send one."""

    async def case(live, notifications):
        key = "notification:fallback:user:7"
        await live.seed(live.tenant_a, key, "queued", "mobile_push_disabled_or_fcm_dormant")
        before = await live.row(live.tenant_a, key)
        out = await _post(notifications, live.tenant_a, key, "queued")
        after = await live.row(live.tenant_a, key)
        assert out.status == "queued" and out.error == "mobile_push_disabled_or_fcm_dormant"
        assert after["updated_at"] == before["updated_at"]
        assert await live.events(after["delivery_id"]) == []

    _run(case, monkeypatch)


def test_the_attempt_route_needs_the_service_token_and_a_signed_tenant():
    """The one route the agent writes through is closed without both credentials."""
    from fastapi.testclient import TestClient

    main, _notifications = _platform()
    client = TestClient(main.app)
    body = {
        "action": "claim",
        "payload": {"tenant_id": str(uuid.uuid4()), "alert_key": "k", "channel": "push"},
    }
    assert client.post("/internal/notifications/delivery/attempts", json=body).status_code == 403
