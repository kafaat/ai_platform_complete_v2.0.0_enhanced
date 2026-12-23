"""EVD-03: the agent audit trail is one rolling window per tenant, inside one total bound.

All tenants used to share one Redis list (``sahool:agent:audit``) trimmed with LTRIM to the
newest N records, so one tenant's volume pushed another tenant's audit records out. Each tenant
now has its own list (``sahool:agent:audit:<tenant>``) with its own cap; the in-memory store
keeps the same partition. Reads return one tenant's records only. The former shared list is
not deleted: it stays readable, filtered by tenant.

A cap per tenant does not bound the total, and the same Redis (``noeviction``) holds the JWT
revocations: once it is full, revoking a token fails. So every list is also counted in one
ledger with one byte limit, whatever the number of tenants.

Backends: the in-memory store, the repository's Redis transaction double
(``tests_v9/redis_txn_double.py``) and a real Redis started for the test (marked
``integration``). ``AGENT_AUDIT_REDIS_CERTIFICATION_REQUIRED=1`` turns a missing Redis into a
failure; the CI unit suite sets it, next to the pinned ``redis-server`` it installs.
"""

from __future__ import annotations

import contextlib
import json
import os
import shlex
import shutil
import socket
import subprocess
import sys
import threading
import time
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.ai_agronomist import agent_stores as S  # noqa: E402
from tests_v9.redis_txn_double import RedisTxnDouble  # noqa: E402

# Read before any importorskip: on a certifying runner a missing Redis is a failure.
_REDIS_REQUIRED = os.getenv("AGENT_AUDIT_REDIS_CERTIFICATION_REQUIRED") == "1"

CAP = 5


def _no_redis(reason: str) -> None:
    if _REDIS_REQUIRED:
        pytest.fail(f"AGENT_AUDIT_REDIS_CERTIFICATION_REQUIRED=1: {reason}")
    pytest.skip(reason)


@contextlib.contextmanager
def _redis_server(workdir: Path, *options: str):
    """A Redis of this test's own on a free loopback port; only this process is stopped."""
    binary = os.getenv("REDIS_SERVER_BIN") or shutil.which("redis-server")
    if binary is None:
        _no_redis("redis-server is not installed")
    try:
        import redis
    except ImportError:
        _no_redis("redis-py is not installed")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    argv = [binary, "--port", str(port), "--bind", "127.0.0.1", "--dir", str(workdir)]
    argv += ["--save", "", "--appendonly", "no", *options]
    proc = subprocess.Popen(  # noqa: S603 — a local test server on a loopback port
        argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL
    )
    client = redis.Redis(host="127.0.0.1", port=port)
    try:
        for _ in range(200):
            try:
                client.ping()
                break
            except redis.ConnectionError:
                time.sleep(0.05)
        else:
            _no_redis("redis-server did not start")
        yield client
    finally:
        client.close()
        proc.terminate()
        proc.wait(timeout=10)


@pytest.fixture(scope="module")
def real_redis(tmp_path_factory):
    with _redis_server(tmp_path_factory.mktemp("redis")) as client:
        yield client


@pytest.fixture(
    params=[
        "memory",
        "redis_double",
        pytest.param("redis_real", marks=pytest.mark.integration),
    ]
)
def backend(request):
    if request.param == "memory":
        return request.param, S.InMemoryAuditStore(max_records=CAP), None
    if request.param == "redis_double":
        client = RedisTxnDouble()
    else:
        client = request.getfixturevalue("real_redis")
        client.flushdb()
    return request.param, S.RedisAuditStore(client, max_records=CAP), client


def _rec(tenant, seq):
    record = {"seq": seq, "tool": "get_field_state", "outcome": "executed"}
    if tenant is not None:
        record["tenant_id"] = tenant
    return record


def _seqs(records):
    return [r["seq"] for r in records]


def test_one_tenants_volume_does_not_trim_another_tenants_audit(backend):
    _, store, _ = backend
    for seq in range(3):
        store.append(_rec("tenant-b", seq))
    for seq in range(2 * CAP):
        store.append(_rec("tenant-a", 100 + seq))
    assert _seqs(store.recent(100, tenant_id="tenant-b")) == [0, 1, 2]


def test_each_tenant_keeps_only_its_own_newest_records(backend):
    _, store, client = backend
    for seq in range(2 * CAP):
        store.append(_rec("tenant-a", seq))
        store.append(_rec("tenant-b", 100 + seq))
    assert _seqs(store.recent(100, tenant_id="tenant-a")) == list(range(CAP, 2 * CAP))
    assert _seqs(store.recent(100, tenant_id="tenant-b")) == list(range(100 + CAP, 100 + 2 * CAP))
    assert _seqs(store.recent(2, tenant_id="tenant-a")) == [2 * CAP - 2, 2 * CAP - 1]
    if client is not None:
        assert len(client.lrange(S.audit_key("tenant-a"), 0, -1)) == CAP
        assert len(client.lrange(S.audit_key("tenant-b"), 0, -1)) == CAP
        assert client.lrange("sahool:agent:audit", 0, -1) == []


def test_readers_see_only_their_tenant(backend):
    _, store, _ = backend
    store.append(_rec("tenant-a", 1))
    store.append(_rec("tenant-b", 2))
    store.append(_rec(None, 3))
    store.append(_rec("", 4))
    assert [r["tenant_id"] for r in store.recent(100, tenant_id="tenant-a")] == ["tenant-a"]
    assert [r["tenant_id"] for r in store.recent(100, tenant_id="tenant-b")] == ["tenant-b"]
    # No tenant (absent or empty) is its own bucket, never mixed with a tenant's.
    assert _seqs(store.recent(100)) == [3, 4]
    assert store.recent(100, tenant_id="tenant-c") == []
    assert store.recent(0, tenant_id="tenant-a") == []


@pytest.mark.parametrize(
    ("tenant", "other"),
    [("a:b", "a"), ("~unscoped", None), ("%none", None), ("a%3Ab", "a:b"), ("a*", "a")],
)
def test_no_tenant_id_can_name_another_tenants_list(backend, tenant, other):
    _, store, _ = backend
    store.append(_rec(tenant, 1))
    store.append(_rec(other, 2))
    assert _seqs(store.recent(100, tenant_id=tenant)) == [1]
    assert _seqs(store.recent(100, tenant_id=other)) == [2]
    assert S.audit_key(tenant) != S.audit_key(other)


def test_audit_keys_stay_under_the_acl_prefix():
    for tenant in ("tenant-1", "a:b", "", None, "ع"):
        assert S.audit_key(tenant).startswith("sahool:agent:audit:")
    assert S.audit_key("tenant-1") == "sahool:agent:audit:tenant-1"


REDIS_KINDS = ["redis_double", pytest.param("redis_real", marks=pytest.mark.integration)]
ALL_KINDS = ["memory", *REDIS_KINDS]


def _client(request, kind):
    if kind == "redis_double":
        return RedisTxnDouble()
    client = request.getfixturevalue("real_redis")
    client.flushdb()
    return client


def _store(request, kind, **limits):
    if kind == "memory":
        return S.InMemoryAuditStore(**limits)
    return S.RedisAuditStore(_client(request, kind), **limits)


def _shared_list(client, count, tenants=("tenant-a", "tenant-b")):
    """Entries written by the previous version: one shared list, all tenants mixed."""
    for seq in range(count):
        client.rpush("sahool:agent:audit", json.dumps(_rec(tenants[seq % len(tenants)], seq)))


@pytest.mark.parametrize("kind", REDIS_KINDS)
def test_former_shared_list_stays_readable_before_a_tenants_new_records(request, kind):
    client = _client(request, kind)
    _shared_list(client, 4)
    store = S.RedisAuditStore(client, max_records=CAP)

    assert _seqs(store.recent(100, tenant_id="tenant-a")) == [0, 2]
    store.append(_rec("tenant-a", 10))
    assert _seqs(store.recent(100, tenant_id="tenant-a")) == [0, 2, 10]
    assert _seqs(store.recent(1, tenant_id="tenant-a")) == [10]
    assert _seqs(store.recent(100, tenant_id="tenant-b")) == [1, 3]


@pytest.mark.parametrize("kind", REDIS_KINDS)
def test_another_tenants_writes_do_not_erase_a_short_shared_list(request, kind):
    # Review of 542367a4: 10 old records were all gone after 10 writes by another tenant.
    client = _client(request, kind)
    _shared_list(client, 10)
    store = S.RedisAuditStore(client, max_records=CAP)
    for seq in range(10):
        store.append(_rec("tenant-c", 100 + seq))
    assert _seqs(store.recent(100, tenant_id="tenant-a")) == [0, 2, 4, 6, 8]
    assert _seqs(store.recent(100, tenant_id="tenant-b")) == [1, 3, 5, 7, 9]


@pytest.mark.parametrize("kind", REDIS_KINDS)
def test_former_shared_list_is_inside_the_total_bound_and_leaves_oldest_first(request, kind):
    client = _client(request, kind)
    _shared_list(client, 200)
    limit = 24 * 1024
    store = S.RedisAuditStore(client, max_records=1000, max_total_bytes=limit)
    for seq in range(200):
        store.append(_rec("tenant-c", 1000 + seq))
        assert store.usage()["bytes"] <= limit
    left = _seqs(json.loads(r) for r in client.lrange("sahool:agent:audit", 0, -1))
    assert 0 < len(left) < 200 and left == list(range(200 - len(left), 200))
    assert store.usage()["dropped"]["total_bytes"] >= 200 - len(left)


# ── the total bound: many tenants must not fill the Redis that holds the revocations ─────────
BIG = "x" * 1500  # close to the 2 KiB a kept field may hold, so few writes fill the server


def _big_rec(tenant, seq):
    return {**_rec(tenant, seq), "params": {"note": BIG}, "result": {"note": BIG}}


def _revoke(client, count):
    """``count`` denylist writes as in ``core/jwt_denylist.py``; True when all were accepted.

    More than one: at the limit Redis may still accept a write in the bytes a client buffer
    has just freed.
    """
    return all(client.setex(f"sahool:jti:revoked:jti-{i}", 3600, "1") for i in range(count))


@pytest.fixture
def small_state_redis(tmp_path):
    """``sahool-redis-state`` at 1/32 of its size: 8mb instead of 256mb, same policy."""
    with _redis_server(
        tmp_path, "--maxmemory", "8mb", "--maxmemory-policy", "noeviction"
    ) as client:
        yield client


@pytest.mark.integration
def test_revocations_are_still_written_with_many_tenants_at_their_audit_cap(small_state_redis):
    client = small_state_redis
    store = S.RedisAuditStore(
        client, max_records=60, max_total_bytes=S.DEFAULT_AUDIT_MAX_TOTAL_BYTES // 32
    )
    for seq in range(60):
        for tenant in range(60):
            store.append(_big_rec(f"tenant-{tenant}", seq))
    memory = client.info("memory")
    assert memory["used_memory"] < memory["maxmemory"] / 2, memory["used_memory_human"]
    assert _revoke(client, 5000) is True


@pytest.mark.integration
def test_the_same_writes_without_the_total_bound_do_refuse_revocations(small_state_redis):
    """Control: this server really is too small for a cap per tenant alone."""
    import redis

    client = small_state_redis
    store = S.RedisAuditStore(client, max_records=60, max_total_bytes=1 << 40)
    with pytest.raises(redis.exceptions.OutOfMemoryError):
        for seq in range(60):
            for tenant in range(60):
                store.append(_big_rec(f"tenant-{tenant}", seq))
    with pytest.raises(redis.exceptions.OutOfMemoryError):
        _revoke(client, 5000)


@pytest.mark.integration
@pytest.mark.parametrize(
    ("tenants", "records", "field"),
    [(400, 1, "x"), (20, 100, "x" * 400), (10, 40, "x" * 1900), (3, 1500, "")],
    ids=["many-tiny", "mixed", "large", "long-lists"],
)
def test_the_ledger_never_counts_less_than_redis_really_uses(real_redis, tenants, records, field):
    client = real_redis
    client.flushdb()
    before = client.info("memory")["used_memory"]
    # Several full fields make a record larger than one 8 KiB list node.
    extra = {f"f{i}": field for i in range(8 if len(field) > 1000 else 1)}
    store = S.RedisAuditStore(client, max_records=10_000, max_total_bytes=1 << 40)
    for seq in range(records):
        for tenant in range(tenants):
            store.append({**_rec(f"tenant-{tenant}", seq), **extra})
    grown = client.info("memory")["used_memory"] - before
    assert grown <= store.usage()["bytes"], (grown, store.usage())


@pytest.mark.parametrize("kind", ALL_KINDS)
def test_total_bytes_stay_bounded_whatever_the_number_of_tenants(request, kind):
    limit = 64 * 1024
    store = _store(request, kind, max_records=50, max_total_bytes=limit)
    for tenant in range(300):
        for seq in range(2):
            store.append(_rec(f"tenant-{tenant}", seq))
    usage = store.usage()
    assert usage["bytes"] <= limit and usage["dropped"]["total_bytes"] > 0
    assert _seqs(store.recent(10, tenant_id="tenant-299")) == [0, 1]  # the newest write is kept


@pytest.mark.parametrize("kind", ALL_KINDS)
def test_the_total_bound_trims_the_largest_tenant_never_a_quiet_one(request, kind):
    store = _store(request, kind, max_records=1000, max_total_bytes=64 * 1024)
    for seq in range(3):
        store.append(_rec("quiet", seq))
    for seq in range(200):
        for tenant in ("noisy-1", "noisy-2"):
            store.append(_big_rec(tenant, seq))
    assert _seqs(store.recent(100, tenant_id="quiet")) == [0, 1, 2]
    kept = _seqs(store.recent(100, tenant_id="noisy-1"))
    assert kept and kept == list(range(200 - len(kept), 200))


@pytest.mark.parametrize("kind", ALL_KINDS)
def test_the_record_being_written_is_kept_even_when_it_alone_exceeds_the_bound(request, kind):
    store = _store(request, kind, max_total_bytes=1024)
    for seq in range(3):
        store.append(_rec("tenant-a", seq))
        assert _seqs(store.recent(10, tenant_id="tenant-a")) == [seq]


@pytest.mark.parametrize("kind", ALL_KINDS)
def test_dropped_records_are_counted_by_reason_and_logged(request, kind, caplog):
    store = _store(request, kind, max_records=2, max_total_bytes=1 << 20)
    with caplog.at_level("WARNING", logger="ai_agronomist.agent_stores"):
        for seq in range(5):
            store.append(_rec("tenant-a", seq))
    assert store.usage()["dropped"] == {"tenant_cap": 3, "total_bytes": 0, "expired": 0}
    lines = [r.getMessage() for r in caplog.records if "audit records dropped" in r.getMessage()]
    assert lines and "tenant_cap=1" in lines[0]

    caplog.clear()
    small = _store(request, kind, max_records=50, max_total_bytes=16 * 1024)
    with caplog.at_level("WARNING", logger="ai_agronomist.agent_stores"):
        for seq in range(20):
            small.append(_big_rec("tenant-a", seq))
    dropped = small.usage()["dropped"]["total_bytes"]
    assert dropped == 20 - len(small.recent(100, tenant_id="tenant-a")) > 0
    lines = [r.getMessage() for r in caplog.records if "audit records dropped" in r.getMessage()]
    assert sum(int(line.split("total_bytes=")[1].split()[0]) for line in lines) == dropped


@pytest.mark.parametrize("kind", ALL_KINDS)
def test_a_list_without_writes_expires_and_the_loss_is_counted(request, kind, monkeypatch, caplog):
    clock = [1_000_000.0]
    monkeypatch.setattr(S, "_now", lambda: clock[0])
    store = _store(request, kind, max_records=CAP, ttl_s=1000)
    for seq in range(3):
        store.append(_rec("gone", seq))
    clock[0] += 600
    store.append(_rec("active", 1))
    clock[0] += 600
    with caplog.at_level("WARNING", logger="ai_agronomist.agent_stores"):
        store.append(_rec("active", 2))
    assert store.recent(10, tenant_id="gone") == []
    assert _seqs(store.recent(10, tenant_id="active")) == [1, 2]
    assert store.usage()["dropped"]["expired"] == 3
    assert any("expired=3" in r.getMessage() for r in caplog.records)


@pytest.mark.integration
def test_redis_itself_expires_every_tenant_list(real_redis):
    real_redis.flushdb()
    store = S.RedisAuditStore(real_redis, ttl_s=1000)
    store.append(_rec("tenant-a", 1))
    # A day later than the ledger's own expiry, which counts and logs the loss.
    assert 1000 < real_redis.ttl(S.audit_key("tenant-a")) <= 1000 + 24 * 3600


@pytest.mark.integration
def test_concurrent_writers_lose_no_record_and_keep_the_ledger_exact(real_redis):
    real_redis.flushdb()
    errors = []

    def write(worker):
        store = S.RedisAuditStore(real_redis, max_records=1000)
        try:
            for seq in range(25):
                store.append(_rec(f"tenant-{worker % 4}", worker * 100 + seq))
        except Exception as exc:  # noqa: BLE001 — reported by the assertion below
            errors.append(exc)

    threads = [threading.Thread(target=write, args=(w,)) for w in range(12)]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert errors == []
    store = S.RedisAuditStore(real_redis)
    assert sum(len(store.recent(1000, tenant_id=f"tenant-{t}")) for t in range(4)) == 300
    assert store.usage()["records"] == 300


@pytest.mark.parametrize("kind", REDIS_KINDS)
@pytest.mark.parametrize("damage", ["not json", "[]", '{"lists": {":a": "x"}}', None])
def test_a_lost_or_damaged_ledger_is_rebuilt_from_the_lists(request, kind, damage):
    client = _client(request, kind)
    store = S.RedisAuditStore(client, max_records=CAP)
    for seq in range(4):
        store.append(_rec("tenant-a", seq))
    before = store.usage()["bytes"]
    if damage is None:
        client.set(S.AUDIT_LEDGER_KEY, "{}")
    else:
        client.set(S.AUDIT_LEDGER_KEY, damage)
    store.append(_rec("tenant-a", 4))
    assert _seqs(store.recent(10, tenant_id="tenant-a")) == [0, 1, 2, 3, 4]
    assert store.usage()["records"] == 5 and store.usage()["bytes"] > before


def test_a_field_outside_params_and_result_is_bounded_too():
    store = S.InMemoryAuditStore()
    store.append({**_rec("tenant-a", 1), "field_id": "f" * 1_000_000})
    (record,) = store.recent(1, tenant_id="tenant-a")
    assert record["field_id"]["truncated"] is True
    assert store.usage()["bytes"] < 10_000


def _compose_redis_state():
    compose = yaml.safe_load((ROOT / "docker-compose.v9.yml").read_text(encoding="utf-8"))
    return shlex.split(str(compose["services"]["sahool-redis-state"]["command"]))


def test_the_default_bound_is_a_small_part_of_the_state_redis(monkeypatch):
    for name in ("RECORDS", "TOTAL_BYTES"):
        monkeypatch.delenv(f"SAHOOL_AGENT_AUDIT_MAX_{name}", raising=False)
    argv = _compose_redis_state()
    assert argv[argv.index("--maxmemory-policy") + 1] == "noeviction"
    maxmemory = argv[argv.index("--maxmemory") + 1]
    assert maxmemory.endswith("mb")
    store = S.InMemoryAuditStore()
    assert store._max_total == S.DEFAULT_AUDIT_MAX_TOTAL_BYTES
    assert store._max_total <= int(maxmemory[:-2]) * 1024 * 1024 // 16
    monkeypatch.setenv("SAHOOL_AGENT_AUDIT_MAX_TOTAL_BYTES", "4096")
    monkeypatch.setenv("SAHOOL_AGENT_AUDIT_TTL_SECONDS", "60")
    assert (S.InMemoryAuditStore()._max_total, S.InMemoryAuditStore()._ttl) == (4096, 60)
    for bad in ("0", "-3", "nope"):
        monkeypatch.setenv("SAHOOL_AGENT_AUDIT_MAX_TOTAL_BYTES", bad)
        assert S.InMemoryAuditStore()._max_total == S.DEFAULT_AUDIT_MAX_TOTAL_BYTES


# ── a tenant id that is not valid Unicode ────────────────────────────────────────────────────
@pytest.mark.parametrize("kind", ALL_KINDS)
@pytest.mark.parametrize("tenant", ["\ud800", "tenant-\udfff-a"])
def test_a_tenant_id_with_a_lone_surrogate_is_refused_and_nothing_is_written(request, kind, tenant):
    store = _store(request, kind)
    for call in (
        lambda: store.append(_rec(tenant, 1)),
        lambda: store.recent(10, tenant_id=tenant),
        lambda: S.audit_key(tenant),
    ):
        with pytest.raises(S.InvalidAuditTenantError) as refused:
            call()
        assert not isinstance(refused.value, UnicodeError)
        str(refused.value).encode("utf-8")  # the message can be logged
    assert store.usage()["records"] == 0


@pytest.mark.parametrize("kind", ALL_KINDS)
def test_a_lone_surrogate_in_another_field_does_not_lose_the_record(request, kind):
    store = _store(request, kind)
    store.append({**_rec("tenant-a", 1), "tool": "\ud800"})
    (record,) = store.recent(1, tenant_id="tenant-a")
    assert record["seq"] == 1 and record["tool"] == {"truncated": True, "unserializable": True}


# ── the compose ACL user ─────────────────────────────────────────────────────────────────────
def _agronomist_rules():
    argv = _compose_redis_state()
    start = argv.index("sahool-ai-agronomist") + 1
    rules = []
    for rule in argv[start:]:
        if rule.startswith("--"):
            break
        rules.append(rule)
    return rules


@pytest.fixture
def as_advisor(real_redis):
    """Log in as the compose user, with its rules as written or as edited by the test."""
    import redis

    opened = []

    def login(edit=lambda rules: rules):
        rules = [r for r in edit(_agronomist_rules()) if not r.startswith(">")]
        version = tuple(int(p) for p in real_redis.info("server")["redis_version"].split(".")[:2])
        if version < (7, 2):  # WAITAOF is newer than this server; the audit does not call it
            rules.remove("+waitaof")
        real_redis.execute_command("ACL", "SETUSER", "advisor-test", "reset", ">pw", *rules)
        port = real_redis.connection_pool.connection_kwargs["port"]
        opened.append(redis.Redis(port=port, username="advisor-test", password="pw"))
        return opened[-1]

    real_redis.flushdb()
    yield login
    for client in opened:
        client.close()
    real_redis.execute_command("ACL", "DELUSER", "advisor-test")


@pytest.mark.integration
def test_the_compose_user_can_append_read_trim_and_expire(as_advisor, real_redis):
    import redis

    client = as_advisor()
    _shared_list(real_redis, 4)
    store = S.RedisAuditStore(client, max_records=CAP, max_total_bytes=12 * 1024)
    for seq in range(20):
        store.append(_big_rec("tenant-a", seq))
    assert _seqs(store.recent(1, tenant_id="tenant-a")) == [19]
    assert real_redis.ttl(S.audit_key("tenant-a")) > 0
    # EXPIRE is granted on the tenant audit keys only.
    for key in ("sahool:agent:approval:x", "sahool:agent:audit", "sahool:jti:revoked:x"):
        with pytest.raises(redis.exceptions.NoPermissionError):
            client.expire(key, 10)


@pytest.mark.integration
@pytest.mark.parametrize("missing", ["~sahool:agent:audit:*", "(+expire ~sahool:agent:audit:*)"])
def test_with_the_former_acl_the_append_raises_and_writes_nothing(as_advisor, real_redis, missing):
    """Why the ACL is deployed before the advisor (ADR-0054)."""
    import redis

    def former(rules):
        assert missing in rules, rules
        return [r for r in rules if r != missing]

    store = S.RedisAuditStore(as_advisor(former))
    with pytest.raises(redis.exceptions.RedisError):
        store.append(_rec("tenant-a", 1))
    assert real_redis.keys("*") == []


@pytest.mark.integration
def test_an_approval_decided_under_the_former_acl_is_completed_once_the_acl_is_deployed(
    as_advisor, real_redis, monkeypatch
):
    """The wrong deploy order through the API: the decision stands, the audit is refused, the
    answer says so, and the same approver's retry writes it after the ACL is fixed."""
    from fastapi.testclient import TestClient

    from services.ai_agronomist import main as M

    record = {
        "id": "apr-1",
        "tenant_id": "tenant-a",
        "tool": "request_imagery_backfill",
        "params": {"field_id": "f-1"},
        "status": "pending",
    }
    headers = {"X-Tenant-Id": "tenant-a", "X-User-Id": "boss", "X-User-Role": "expert"}
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "test-agent-token")
    client = TestClient(M.app)

    def approve():
        return client.post(
            "/v1/approvals/approve", json={"approval": {"id": "apr-1"}}, headers=headers
        )

    former = as_advisor(lambda rules: [r for r in rules if r != "~sahool:agent:audit:*"])
    monkeypatch.setattr(M, "_APPROVAL_STORE", S.RedisApprovalStore(former))
    monkeypatch.setattr(M, "_AUDIT_STORE", S.RedisAuditStore(former))
    M._APPROVAL_STORE.create(record)
    refused = approve()
    assert refused.status_code == 503
    assert refused.json()["detail"] == "approval_decided_audit_unavailable"
    assert M._APPROVAL_STORE.get("apr-1")["status"] == "approved"

    fixed = as_advisor()
    monkeypatch.setattr(M, "_APPROVAL_STORE", S.RedisApprovalStore(fixed))
    monkeypatch.setattr(M, "_AUDIT_STORE", S.RedisAuditStore(fixed))
    again = approve()
    assert again.status_code == 200 and again.json()["replayed"] is True
    (audit,) = M._AUDIT_STORE.recent(10, tenant_id="tenant-a")
    assert audit["outcome"] == "approved" and audit["user_id"] == "boss"


# ── the certification switch ─────────────────────────────────────────────────────────────────
@pytest.mark.parametrize(
    ("required", "outcome"), [(True, pytest.fail.Exception), (False, pytest.skip.Exception)]
)
def test_a_missing_redis_fails_only_when_certification_is_required(
    monkeypatch, tmp_path, required, outcome
):
    monkeypatch.setattr(sys.modules[__name__], "_REDIS_REQUIRED", required)
    monkeypatch.delenv("REDIS_SERVER_BIN", raising=False)
    monkeypatch.setenv("PATH", str(tmp_path))
    # Both outcomes are caught: an escaping skip would skip this test instead of failing it.
    with pytest.raises((pytest.fail.Exception, pytest.skip.Exception)) as raised:
        with _redis_server(tmp_path):
            pass
    assert raised.type is outcome and "redis-server is not installed" in str(raised.value)


def test_ci_runs_this_file_with_the_switch_where_redis_server_is_installed():
    workflow = yaml.safe_load((ROOT / ".github/workflows/ci.yml").read_text(encoding="utf-8"))
    switched = []
    for job in workflow["jobs"].values():
        installed = False
        for step in job.get("steps", []):
            run = str(step.get("run") or "")
            installed = installed or "bin/redis-server" in run
            env = step.get("env") or {}
            if str(env.get("AGENT_AUDIT_REDIS_CERTIFICATION_REQUIRED")) == "1":
                assert installed, step.get("name")
                assert "if" not in step and not step.get("continue-on-error"), step.get("name")
                switched.append(run)
    assert any('-m "unit and not tree_writer"' in run for run in switched), switched
