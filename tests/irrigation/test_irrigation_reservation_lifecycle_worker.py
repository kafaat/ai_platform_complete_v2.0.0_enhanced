from __future__ import annotations

import asyncio
import sys
from pathlib import Path
from uuid import UUID

SERVICE = Path(__file__).resolve().parents[2] / "services" / "sahool-platform"
if str(SERVICE) not in sys.path:
    sys.path.insert(0, str(SERVICE))

from api import irrigation_reservation_lifecycle_worker as worker  # noqa: E402

TENANT = UUID("11111111-1111-1111-1111-111111111111")


class _Tx:
    def __init__(self, conn, isolation):
        self.conn = conn
        self.isolation = isolation

    async def __aenter__(self):
        assert self.conn.isolation is None
        self.conn.isolation = self.isolation
        return self

    async def __aexit__(self, *_):
        self.conn.isolation = None
        return False


class _Conn:
    def __init__(self):
        self.executed = []
        self.isolation = None

    def is_in_transaction(self):
        return self.isolation is not None

    async def fetchval(self, sql):
        assert sql == "SHOW transaction_isolation" and self.is_in_transaction()
        return self.isolation.replace("_", " ")

    async def fetch(self, _sql, *args):
        return [] if args else [{"tenant_id": TENANT}]

    async def execute(self, sql, *args):
        self.executed.append((sql, args))

    def transaction(self, *, isolation):
        assert isolation == "read_committed"
        return _Tx(self, isolation)


class _Acquire:
    def __init__(self, conn):
        self.conn = conn

    async def __aenter__(self):
        return self.conn

    async def __aexit__(self, *_):
        return False


class _Pool:
    def __init__(self, conn):
        self.conn = conn

    def acquire(self):
        return _Acquire(self.conn)


def test_sweep_scopes_tenant_and_uses_governed_expiry(monkeypatch):
    conn = _Conn()
    seen = []

    async def fake_expire(_conn, *, tenant_id, now=None):
        seen.append(tenant_id)
        return 2

    monkeypatch.setattr(worker, "expire_due", fake_expire)
    total = asyncio.run(worker.expire_all_tenants(_Pool(conn)))
    assert total == 2
    assert seen == [TENANT]
    assert any("app.current_tenant" in sql for sql, _ in conn.executed)


class _RaisingPool:
    def acquire(self):
        raise RuntimeError("pool exhausted")


def _heartbeat_in(tmp_path, monkeypatch):
    monkeypatch.setenv("WORKER_HEARTBEAT_DIR", str(tmp_path))
    from api.worker_heartbeat import HeartbeatState, read_heartbeat

    return HeartbeatState(worker.WORKER_NAME), read_heartbeat


def test_a_sweep_leaves_a_fresh_running_heartbeat_the_probe_accepts(tmp_path, monkeypatch):
    """WORKERS-INHERIT-AN-HTTP-HEALTHCHECK-THEY-CANNOT-ANSWER-01: the compose probe reads this
    file; without it the worker inherits the platform image's curl :8000 check and is unhealthy
    forever. The probe's own evaluator must accept what one sweep writes."""
    from api.worker_heartbeat import evaluate_heartbeat

    hb, read = _heartbeat_in(tmp_path, monkeypatch)
    monkeypatch.setattr(worker, "expire_all_tenants", _AsyncReturn(2))
    assert asyncio.run(worker.sweep_once(_Pool(_Conn()), hb)) == 2
    data = read(worker.WORKER_NAME)
    assert data is not None and data["current_state"] == "running"
    assert data["processed_total"] == 2
    ok, reason = evaluate_heartbeat(data, now_epoch=data["last_poll_at"] + 1, max_age_seconds=120)
    assert ok, reason


def test_a_failing_sweep_marks_the_heartbeat_failed_but_keeps_the_worker_alive(
    tmp_path, monkeypatch
):
    from api.worker_heartbeat import evaluate_heartbeat

    hb, read = _heartbeat_in(tmp_path, monkeypatch)
    # No exception escapes (liveness preserved) …
    assert asyncio.run(worker.sweep_once(_RaisingPool(), hb)) == 0
    data = read(worker.WORKER_NAME)
    # … and the probe reports the failure with its text rather than a silent green.
    assert data is not None and data["current_state"] == "failed"
    assert "pool exhausted" in data["last_error"]
    ok, reason = evaluate_heartbeat(data, now_epoch=data["last_poll_at"] + 1, max_age_seconds=120)
    assert not ok and reason.startswith("worker_state_failed:")


class _AsyncReturn:
    def __init__(self, value):
        self.value = value

    async def __call__(self, *_a, **_k):
        return self.value


def test_the_probe_max_age_follows_the_configured_poll_interval(monkeypatch):
    """Copilot on #995: a fixed `--max-age 120` in compose declared a worker with a legitimate
    180-second poll interval dead after every sweep. The probe derives its tolerance from the
    same setting the loop reads, with a floor for short intervals."""
    monkeypatch.delenv("IRRIGATION_RESERVATION_LIFECYCLE_POLL_SECONDS", raising=False)
    assert worker.probe_max_age_seconds() == 120.0  # default 15s × 8 = 120 → floor holds
    monkeypatch.setenv("IRRIGATION_RESERVATION_LIFECYCLE_POLL_SECONDS", "180")
    assert worker.probe_max_age_seconds() == 8 * 180.0
    monkeypatch.setenv("IRRIGATION_RESERVATION_LIFECYCLE_POLL_SECONDS", "5")
    assert worker.probe_max_age_seconds() == 120.0  # floor, not 40


def test_the_probe_entrypoint_reads_the_heartbeat_the_worker_writes(tmp_path, monkeypatch):
    hb, _ = _heartbeat_in(tmp_path, monkeypatch)
    assert worker.main(["--probe"]) == 1  # nothing written yet → unhealthy, honestly
    hb.mark_poll(0)
    hb.write()
    assert worker.main(["--probe"]) == 0


def test_poll_interval_is_fail_safe(monkeypatch):
    monkeypatch.setenv("IRRIGATION_RESERVATION_LIFECYCLE_POLL_SECONDS", "bad")
    assert worker.poll_seconds() == 15.0
    monkeypatch.setenv("IRRIGATION_RESERVATION_LIFECYCLE_POLL_SECONDS", "0")
    assert worker.poll_seconds() == 1.0


OTHER = UUID("22222222-2222-2222-2222-222222222222")
HELD = UUID("33333333-3333-3333-3333-333333333333")


class _ReconciliationConn(_Conn):
    def __init__(self, *, held=True, fail=False, partial=False):
        super().__init__()
        self.held = held
        self.fail = fail
        self.partial = partial
        self.scope = None
        self.reads = []
        self.expiry_cutoffs = {}

    async def fetch(self, sql, *args):
        if not args:
            return [{"tenant_id": TENANT}, {"tenant_id": OTHER}]
        assert self.scope == str(args[0])
        if "NOT EXISTS" in sql:
            self.expiry_cutoffs[args[0]] = args[1]
            return []
        if "period_volume_budgets" not in sql:
            assert "partially_terminal_recovered" in sql
            assert args[2] == 1 and self.expiry_cutoffs[args[0]] == args[1]
            return [{"reservation_id": HELD}] if self.partial and args[0] == TENANT else []
        assert "period_volume_budgets" in sql
        assert self.expiry_cutoffs[args[0]] == args[1]
        if self.fail:
            raise RuntimeError("reconciliation read unavailable")
        self.reads.append((sql, args))
        return [{"reservation_id": HELD}] if self.held and args[0] == TENANT else []

    async def execute(self, sql, *args):
        assert "app.current_tenant" in sql
        self.scope = args[0]


def test_held_reservations_are_reported_without_counting_them_as_expired(
    tmp_path, monkeypatch, caplog
):
    hb, read = _heartbeat_in(tmp_path, monkeypatch)
    conn = _ReconciliationConn()
    assert asyncio.run(worker.sweep_once(_Pool(conn), hb)) == 0
    assert [args[0] for _, args in conn.reads] == [TENANT, OTHER]
    assert all("LIMIT $3" in sql and args[2] == 1 for sql, args in conn.reads)
    assert "AQUIFER_RECONCILIATION_REQUIRED" in caplog.text
    assert "affected_tenants=1" in caplog.text
    assert str(HELD) not in caplog.text and str(TENANT) not in caplog.text
    data = read(worker.WORKER_NAME)
    assert data["processed_total"] == 0 and data["current_state"] == "running"


def test_empty_reconciliation_does_not_warn(tmp_path, monkeypatch, caplog):
    hb, _ = _heartbeat_in(tmp_path, monkeypatch)
    conn = _ReconciliationConn(held=False)
    assert asyncio.run(worker.sweep_once(_Pool(conn), hb)) == 0
    assert len(conn.reads) == 2
    assert "AQUIFER_RECONCILIATION_REQUIRED" not in caplog.text


def test_failed_reconciliation_read_is_not_reported_as_healthy(tmp_path, monkeypatch):
    hb, read = _heartbeat_in(tmp_path, monkeypatch)
    assert asyncio.run(worker.sweep_once(_Pool(_ReconciliationConn(fail=True)), hb)) == 0
    data = read(worker.WORKER_NAME)
    assert data["current_state"] == "failed"
    assert "reconciliation read unavailable" in data["last_error"]


def test_partial_recovery_warning_is_distinct_and_not_expiry(caplog):
    conn = _ReconciliationConn(held=False, partial=True)
    assert asyncio.run(worker.expire_all_tenants(_Pool(conn))) == 0
    assert "PARTIAL_RECOVERY_RECONCILIATION_REQUIRED affected_tenants=1" in caplog.text
    assert "AQUIFER_RECONCILIATION_REQUIRED" not in caplog.text
    assert str(HELD) not in caplog.text and str(TENANT) not in caplog.text
