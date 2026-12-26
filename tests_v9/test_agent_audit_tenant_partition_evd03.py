"""EVD-03: the agent audit trail is rolling windows per tenant, inside one total bound.

All tenants used to share one Redis list (``sahool:agent:audit``) trimmed with LTRIM to the
newest N records, so one tenant's volume pushed another tenant's audit records out. Each tenant
now has its own list (``sahool:agent:audit:<tenant>``) with its own cap; the in-memory store
keeps the same partition. Reads return one tenant's records only. The former shared list is
not deleted: it stays readable, filtered by tenant.

A cap per tenant does not bound the total, and the same Redis (``noeviction``) holds the JWT
revocations: once it is full, revoking a token fails. So every list is also counted in one
ledger with one byte limit, whatever the number of tenants. The replies the store asks for count
toward that memory too, so none is longer than one page of records.

Approval decisions have a list of their own per tenant, out of reach of tool-call audits, and
every record has an id, so a lost reply or a repeated call never writes it twice.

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
from types import SimpleNamespace

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.ai_agronomist import agent_stores as S  # noqa: E402
from tests_v9.advisor_receipt_support import owner_verifies, with_receipt  # noqa: E402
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
    [
        ("a:b", "a"),
        ("~unscoped", None),
        ("%none", None),
        ("none", None),
        ("a%3Ab", "a:b"),
        ("a*", "a"),
    ],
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
    # Exact keys: an unencoded ":" would nest one tenant under another.
    assert S.audit_key("a:b") == "sahool:agent:audit:a%3Ab"
    assert S.audit_key(None) == "sahool:agent:audit:%none"
    assert S.audit_key("a:b", decisions=True) == "sahool:agent:audit:%approval:a%3Ab"
    assert S.audit_key(None, decisions=True) == "sahool:agent:audit:%approval:%none"
    named = {S.audit_key(t) for t in ("%approval:t", "%ledger", "%measuring", "approval:t")}
    assert not named & {S.audit_key("t", decisions=True), S.AUDIT_LEDGER_KEY, S.AUDIT_MEASURING_KEY}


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


# ── how much one append may read ────────────────────────────────────────────────────────────
def _full_then_bounded(records=3000):
    """A counted shared list far over the bound of the store returned with it."""
    client = RedisTxnDouble()
    _shared_list(client, records)
    S.RedisAuditStore(client, max_total_bytes=1 << 40).append(_rec("tenant-c", 0))
    assert S.RedisAuditStore(client).usage()["records"] == records + 1
    return client, S.RedisAuditStore(client, max_total_bytes=16 * 1024)


def test_one_append_drops_at_most_its_pages_and_the_next_ones_go_on():
    client, store = _full_then_bounded()
    per_append = S._AUDIT_TRIM_PAGES * S._AUDIT_PAGE
    for seq in range(1, 4):
        store.append(_rec("tenant-c", seq))
        assert store.usage()["dropped"]["total_bytes"] == seq * per_append
    assert len(client.lists["sahool:agent:audit"]) == 3000 - 3 * per_append


def test_a_lost_race_halves_what_the_next_attempt_reads():
    """The more an attempt reads under WATCH, the longer another writer has to win again."""
    client, store = _full_then_bounded()
    client.on_watched_get = lambda: client._touch(S.AUDIT_LEDGER_KEY)  # one lost race
    store.append(_rec("tenant-c", 1))
    assert client.on_watched_get is None
    assert store.usage()["dropped"]["total_bytes"] == S._AUDIT_TRIM_PAGES * S._AUDIT_PAGE // 2


# ── lists the ledger does not know are measured in pages, by one writer ──────────────────────
@pytest.mark.parametrize("ledger_lost", [False, True], ids=["first-deploy", "ledger-lost"])
def test_no_reply_is_ever_longer_than_one_page(ledger_lost):
    client = RedisTxnDouble()
    _shared_list(client, 3000)
    store = S.RedisAuditStore(client, max_records=1000)
    if ledger_lost:
        for seq in range(700):
            store.append(_rec("tenant-a", seq))
        del client.kv[S.AUDIT_LEDGER_KEY]
        client.tick(1)  # the released claim expires
    client.largest_reply = 0
    store.append(_rec("tenant-a", 9000))
    assert 0 < client.largest_reply <= 64
    usage = store.usage()
    assert usage["records"] == (3701 if ledger_lost else 3001) and usage["being_measured"] == 0


def test_an_unmeasured_list_stays_whole_and_is_measured_in_turns(monkeypatch):
    """Each claim holder goes on from where the previous one stopped."""
    monkeypatch.setattr(S, "_AUDIT_MEASURE_BUDGET_S", 0)
    client = RedisTxnDouble()
    _shared_list(client, 1000)
    store = S.RedisAuditStore(client, max_total_bytes=32 * 1024)
    counted = []
    for seq in range(100):
        client.tick(1)  # the claim the last writer released expires
        store.append(_rec("tenant-c", seq))
        entry = json.loads(client.kv[S.AUDIT_LEDGER_KEY])["lists"][""]
        counted.append(entry[0])
        if not store.usage()["being_measured"]:
            break
        assert len(client.lists["sahool:agent:audit"]) == 1000  # nothing trimmed until it is known
    assert len(counted) > 5 and counted[:-1] == sorted(counted[:-1])
    for seq in range(100, 110):
        store.append(_rec("tenant-c", seq))
    assert store.usage()["bytes"] <= 32 * 1024


def test_a_writer_that_died_while_measuring_does_not_stop_the_others():
    client = RedisTxnDouble()
    _shared_list(client, 500)
    client.set(S.AUDIT_MEASURING_KEY, "1", nx=True, ex=S._AUDIT_MEASURE_CLAIM_S)  # and it is gone
    store = S.RedisAuditStore(client)
    store.append(_rec("tenant-a", 1))
    assert _seqs(store.recent(1, tenant_id="tenant-a")) == [1]
    assert store.usage()["being_measured"] == 1  # one page only, without the claim
    assert store.usage()["records"] < 500
    client.tick(S._AUDIT_MEASURE_CLAIM_S)
    store.append(_rec("tenant-a", 2))
    assert store.usage()["being_measured"] == 0 and store.usage()["records"] == 502
    assert client.ttl(S.AUDIT_MEASURING_KEY) in (-2, 1)  # released, not left to its expiry


def test_the_claim_carries_an_expiry_while_it_is_used(monkeypatch):
    """Without one, a writer that dies while measuring would stop the measuring for good."""
    client = RedisTxnDouble()
    _shared_list(client, 500)
    lrange, seen = client.lrange, set()

    def watched(key, start, end):
        seen.add(client.ttl(S.AUDIT_MEASURING_KEY))
        return lrange(key, start, end)

    monkeypatch.setattr(client, "lrange", watched)
    S.RedisAuditStore(client).append(_rec("tenant-a", 1))
    assert seen == {-2, S._AUDIT_MEASURE_CLAIM_S}  # before the claim, then under it


def test_a_list_that_is_not_counted_yet_does_not_expire(monkeypatch):
    """Only its oldest records are counted, so only those would go and the rest be forgotten."""
    clock = [1_000_000.0]
    monkeypatch.setattr(S, "_now", lambda: clock[0])
    client = RedisTxnDouble()
    _shared_list(client, 500)
    client.set(S.AUDIT_MEASURING_KEY, "1", nx=True, ex=S._AUDIT_MEASURE_CLAIM_S)  # held elsewhere
    store = S.RedisAuditStore(client, ttl_s=1000)
    store.append(_rec("tenant-a", 1))
    clock[0] += 5000
    store.append(_rec("tenant-b", 2))
    assert len(client.lists["sahool:agent:audit"]) == 500
    usage = store.usage()
    assert usage["being_measured"] == 1 and usage["dropped"]["expired"] == 1  # tenant-a's record


def test_the_claim_holder_also_measures_a_list_opened_after_it_read_the_ledger():
    client = RedisTxnDouble()
    _shared_list(client, 200)
    for seq in range(200):  # a list no ledger knows, seen first by another writer
        client.rpush(S.audit_key("tenant-b"), json.dumps(_rec("tenant-b", seq)))

    def another_writer():
        client.set(S.AUDIT_MEASURING_KEY, "1", ex=S._AUDIT_MEASURE_CLAIM_S)  # held elsewhere
        S.RedisAuditStore(client).append(_rec("tenant-b", 200))
        assert json.loads(client.kv[S.AUDIT_LEDGER_KEY])["open"] == ["", ":tenant-b"]
        del client.kv[S.AUDIT_MEASURING_KEY]

    client.on_watched_get = another_writer
    store = S.RedisAuditStore(client)
    store.append(_rec("tenant-a", 1))
    assert store.usage()["being_measured"] == 0 and store.usage()["records"] == 402


def test_counts_are_not_used_once_the_claim_has_expired(monkeypatch):
    """Another writer may have finished and trimmed the list by then."""
    clock = [100.0]
    monkeypatch.setattr(S, "time", SimpleNamespace(monotonic=lambda: clock[0], time=time.time))
    client = RedisTxnDouble()
    _shared_list(client, 100)
    claim = S._MeasuringClaim(client)
    assert claim.take()
    claim.measure({""})
    assert claim.measured()[""][0] == 100
    clock[0] += S._AUDIT_MEASURE_CLAIM_S
    assert claim.measured() == {}


def test_a_failure_while_measuring_does_not_lose_the_record(monkeypatch):
    client = RedisTxnDouble()
    _shared_list(client, 500)
    lrange = client.lrange
    failures = [ConnectionError("gone")]

    def broken(key, start, end):
        if start == 3 * S._AUDIT_PAGE and failures:
            raise failures.pop()
        return lrange(key, start, end)

    monkeypatch.setattr(client, "lrange", broken)
    store = S.RedisAuditStore(client)
    store.append(_rec("tenant-a", 1))
    assert store.usage()["being_measured"] == 1 and store.usage()["not_written"] == 0
    assert failures == []
    client.tick(1)
    store.append(_rec("tenant-a", 2))
    assert store.usage()["records"] == 502


def test_what_an_old_version_still_writes_to_the_shared_list_is_counted():
    client = RedisTxnDouble()
    _shared_list(client, 10)
    limit = 32 * 1024
    store = S.RedisAuditStore(client, max_total_bytes=limit)
    for seq in range(300):
        client.rpush("sahool:agent:audit", json.dumps(_big_rec("tenant-b", seq)))
        store.append(_rec("tenant-a", seq))
        stored = sum(len(r) for name in client.lists for r in client.lists[name])
        assert store.usage()["bytes"] <= limit and stored <= limit + 4096


@pytest.mark.integration
@pytest.mark.parametrize("ledger_lost", [False, True], ids=["first-deploy", "ledger-lost"])
def test_revocations_are_accepted_while_a_full_shared_list_is_measured(tmp_path, ledger_lost):
    """Review B1: every first writer read the whole old list at once, on each retry; the replies
    filled Redis and token revocations were refused for seconds."""
    import redis

    with _redis_server(
        tmp_path, "--maxmemory", "64mb", "--maxmemory-policy", "noeviction"
    ) as admin:
        with admin.pipeline(transaction=False) as pipe:
            for seq in range(10_000):
                pipe.rpush(
                    "sahool:agent:audit",
                    json.dumps({**_rec("tenant-old", seq), "note": "x" * 1800}),
                )
            pipe.execute()
        if ledger_lost:
            for seq in range(100):
                S.RedisAuditStore(admin).append(_rec("tenant-old", seq))
            admin.delete(S.AUDIT_LEDGER_KEY)
        # Leave room for a page per writer, not for one more copy of the list.
        fill = 64 * 1024 * 1024 - admin.info("memory")["used_memory"] - 12 * 1024 * 1024
        for part in range(fill >> 18):  # in small values: the request buffer counts as well
            admin.set(f"filler:{part}", b"x" * (1 << 18))
        port = admin.connection_pool.connection_kwargs["port"]
        refused, failed, revoked = [], [], [0]
        go, done = threading.Event(), threading.Event()

        def write(worker):
            go.wait()
            try:
                with redis.Redis(port=port) as client:
                    store = S.RedisAuditStore(client)
                    for seq in range(4):
                        store.append(_rec(f"tenant-{worker}", seq))
            except Exception as exc:  # noqa: BLE001 — reported by the assertion below
                failed.append(exc)

        def revoke():
            with redis.Redis(port=port) as client:
                while not done.is_set():
                    try:
                        client.setex(f"sahool:jti:revoked:{revoked[0]}", 3600, "1")
                        revoked[0] += 1
                    except redis.RedisError as exc:
                        refused.append(exc)

        writers = [threading.Thread(target=write, args=(w,)) for w in range(12)]
        revoker = threading.Thread(target=revoke)
        for thread in [revoker, *writers]:
            thread.start()
        go.set()
        for thread in writers:
            thread.join()
        done.set()
        revoker.join()
        assert (refused, failed) == ([], []) and revoked[0] > 0
        assert S.RedisAuditStore(admin).usage()["being_measured"] == 0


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


@pytest.mark.parametrize("kind", ALL_KINDS)
def test_a_list_that_is_still_written_never_expires(request, kind, monkeypatch):
    clock = [1_000_000.0]
    monkeypatch.setattr(S, "_now", lambda: clock[0])
    store = _store(request, kind, max_records=CAP, ttl_s=1000)
    for seq in range(3):  # at 0, 600 and 1200: the first is older than the TTL, the list is not
        store.append(_rec("tenant-a", seq))
        clock[0] += 600
    assert _seqs(store.recent(10, tenant_id="tenant-a")) == [0, 1, 2]
    assert store.usage()["dropped"]["expired"] == 0


@pytest.mark.parametrize("kind", ALL_KINDS)
def test_a_tenant_that_comes_back_after_its_expiry_starts_from_its_new_record(
    request, kind, monkeypatch
):
    clock = [1_000_000.0]
    monkeypatch.setattr(S, "_now", lambda: clock[0])
    store = _store(request, kind, max_records=CAP, ttl_s=1000)
    for seq in range(3):
        store.append(_rec("tenant-a", seq))
    clock[0] += 1200
    store.append(_rec("tenant-a", 3))
    # The expired records are not measured again into the new list.
    assert _seqs(store.recent(10, tenant_id="tenant-a")) == [3]
    usage = store.usage()
    assert (usage["records"], usage["dropped"]["expired"]) == (1, 3)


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
@pytest.mark.parametrize(
    "damage",
    [
        "not json",
        "[]",
        "{}",
        '{"lists": {":a": "x"}}',
        '{"lists": {":tenant-a": [Infinity, 1, 1]}}',
        '{"lists": {":tenant-a": [1, NaN, 1]}}',
        '{"lists": {":tenant-a": [1, 1, 1e999]}}',
        '{"lists": {":tenant-a": [4, -99999999, 1]}}',
        None,
    ],
)
def test_a_lost_or_damaged_ledger_is_rebuilt_from_the_lists(request, kind, damage, caplog):
    client = _client(request, kind)
    store = S.RedisAuditStore(client, max_records=CAP)
    for seq in range(4):
        store.append(_rec("tenant-a", seq))
    before = store.usage()["bytes"]
    client.set(S.AUDIT_LEDGER_KEY, "" if damage is None else damage)
    with caplog.at_level("WARNING", logger="ai_agronomist.agent_stores"):
        store.append(_rec("tenant-a", 4))
    assert _seqs(store.recent(10, tenant_id="tenant-a")) == [0, 1, 2, 3, 4]
    assert store.usage()["records"] == 5 and store.usage()["bytes"] > before
    assert store.usage()["dropped"] == {"tenant_cap": 0, "total_bytes": 0, "expired": 0}
    state = "missing" if damage is None else "unreadable"
    lines = [r.getMessage() for r in caplog.records]
    assert any(f"ledger was {state}" in line for line in lines), lines


@pytest.mark.parametrize("kind", REDIS_KINDS)
def test_a_ledger_entry_for_records_that_are_not_there_is_forgotten_at_once(request, kind):
    client = _client(request, kind)
    client.set(S.AUDIT_LEDGER_KEY, '{"lists": {":gone": [100000, 99999999, 9000000000000]}}')
    store = S.RedisAuditStore(client)
    store.append(_rec("tenant-a", 1))
    usage = store.usage()
    assert (usage["lists"], usage["records"]) == (1, 1)
    assert usage["dropped"]["expired"] == 100_000


@pytest.mark.parametrize("kind", REDIS_KINDS)
def test_a_last_append_in_the_future_does_not_keep_a_list_for_ever(request, kind, monkeypatch):
    clock = [1_000_000.0]
    monkeypatch.setattr(S, "_now", lambda: clock[0])
    client = _client(request, kind)
    client.set(S.AUDIT_LEDGER_KEY, '{"lists": {":skewed": [3, 5000, 9000000000000]}}')
    store = S.RedisAuditStore(client, ttl_s=1000)
    store.append(_rec("tenant-a", 1))
    assert store.usage()["records"] == 4
    clock[0] += 1200
    store.append(_rec("tenant-a", 2))
    assert store.usage()["dropped"]["expired"] == 4  # the skewed list, and tenant-a's first


# ── approval decisions: out of reach of tool audits ──────────────────────────────────────────
def _decision(tenant, approval_id, outcome="approved"):
    return {
        "audit_id": f"{outcome}:{approval_id}",
        "tenant_id": tenant,
        "tool": "create_prescription_map",
        "outcome": outcome,
        "input_hash": approval_id,
    }


def _outcomes(store, tenant):
    return [r["outcome"] for r in store.recent(10_000, tenant_id=tenant)]


@pytest.mark.parametrize("kind", ALL_KINDS)
def test_tool_audits_never_trim_an_approval_decision(request, kind):
    """1,000 read-tool audits used to push the "approved" record out of the tenant's window."""
    store = _store(request, kind, max_records=CAP, max_total_bytes=48 * 1024)
    decisions = ["approved", "denied", "resumed_for_domain_execution", "resumed_for_scouting_draft"]
    for outcome in decisions:
        store.append(_decision("tenant-a", "apr-1", outcome))
    for seq in range(4 * CAP):  # by the tenant's own cap
        store.append(_rec("tenant-a", seq))
    for seq in range(60):  # and by the total bound
        store.append(_big_rec("tenant-b", seq))
        store.append(_big_rec("tenant-a", seq))
    assert store.usage()["dropped"]["total_bytes"] > 0
    assert _outcomes(store, "tenant-a")[:4] == decisions
    assert store.usage()["decisions_dropped"] == 0
    assert store.usage()["bytes"] <= 48 * 1024  # inside the same bound


@pytest.mark.parametrize("kind", ALL_KINDS)
def test_decisions_are_trimmed_last_and_each_loss_is_counted_and_logged(request, kind, caplog):
    store = _store(request, kind, max_records=1000, max_total_bytes=24 * 1024)
    store.append(_rec("tenant-b", 1))
    with caplog.at_level("ERROR", logger="ai_agronomist.agent_stores"):
        for seq in range(200):
            store.append(_decision("tenant-a", f"apr-{seq}"))
    kept = _outcomes(store, "tenant-a")
    usage = store.usage()
    assert usage["bytes"] <= 24 * 1024 and 0 < len(kept) < 200
    assert usage["decisions_dropped"] == 200 - len(kept)
    assert store.recent(10, tenant_id="tenant-b") == []  # every other record left first
    lines = [r.getMessage() for r in caplog.records if "approval decisions" in r.getMessage()]
    assert sum(int(line.split()[0]) for line in lines) == 200 - len(kept)


# ── one record once, whatever happens to the reply ───────────────────────────────────────────
def _lose_exec_replies(client, monkeypatch, count):
    """The next ``count`` transactions are committed and their replies lost, as redis-py says it."""
    from redis.exceptions import WatchError

    left = [count]
    pipeline = client.pipeline

    def lossy(*args, **kwargs):
        pipe = pipeline(*args, **kwargs)
        execute = pipe.execute

        def run(*a, **k):
            replies = execute(*a, **k)
            if left[0]:
                left[0] -= 1
                raise WatchError("A ConnectionError occurred while watching one or more keys")
            return replies

        pipe.execute = run
        return pipe

    monkeypatch.setattr(client, "pipeline", lossy)
    return left


@pytest.mark.parametrize("kind", REDIS_KINDS)
@pytest.mark.parametrize("lost", [1, 999])
def test_a_lost_exec_reply_does_not_write_the_record_again(request, kind, lost, monkeypatch):
    """The reply of a committed EXEC was lost: append tried again, up to 60 copies."""
    client = _client(request, kind)
    store = S.RedisAuditStore(client)
    store.append(_rec("tenant-a", 0))
    _lose_exec_replies(client, monkeypatch, lost)
    store.append(_rec("tenant-a", 1))
    assert _seqs(store.recent(100, tenant_id="tenant-a")) == [0, 1]
    assert store.usage()["records"] == 2 and store.usage()["not_written"] == 0


@pytest.mark.parametrize("kind", ALL_KINDS)
def test_a_record_that_names_its_id_is_written_once(request, kind):
    store = _store(request, kind, max_records=1000)
    store.append(_decision("tenant-a", "apr-0"))
    for seq in range(1, 150):  # more than one page behind the newest record
        store.append(_decision("tenant-a", f"apr-{seq}"))
    for _ in range(3):
        store.append(_decision("tenant-a", "apr-0"))
    store.append(_decision("tenant-b", "apr-0"))  # the same id of another tenant is its own
    assert len(store.recent(1000, tenant_id="tenant-a")) == 150
    assert len(store.recent(1000, tenant_id="tenant-b")) == 1
    records = [_rec("tenant-c", 1), _rec("tenant-c", 1)]  # no id chosen: two events, two records
    for record in records:
        store.append(record)
    assert len({r["audit_id"] for r in store.recent(10, tenant_id="tenant-c")}) == 2
    assert "audit_id" not in records[0]


@pytest.mark.parametrize("kind", ALL_KINDS)
def test_an_id_that_only_appears_as_text_in_another_record_is_not_that_record(request, kind):
    store = _store(request, kind)
    store.append({**_decision("tenant-a", "apr-1", "denied"), "result_summary": "approved:apr-0"})
    store.append(_decision("tenant-a", "apr-0"))
    assert _outcomes(store, "tenant-a") == ["denied", "approved"]


# ── a reused approval id is a new decision ───────────────────────────────────────────────────
class _ApprovalRoutes:
    """The advisor's approval routes over one backend, with a clock the test sets."""

    def __init__(self, request, monkeypatch, kind):
        from fastapi.testclient import TestClient

        from services.ai_agronomist import main as M

        self.kind, self.now = kind, "2026-12-01T08:00:00Z"
        self.redis = None if kind == "memory" else _client(request, kind)
        if self.redis is None:
            self.approvals, self.audit = S.InMemoryApprovalStore(), S.InMemoryAuditStore()
        else:
            self.approvals = S.RedisApprovalStore(self.redis)
            self.audit = S.RedisAuditStore(self.redis)
        monkeypatch.setattr(M, "_APPROVAL_STORE", self.approvals)
        monkeypatch.setattr(M, "_AUDIT_STORE", self.audit)
        monkeypatch.setattr(M, "_utc_timestamp", lambda: self.now)
        owner_verifies(monkeypatch)
        self.http = TestClient(M.app)

    def request(self, input_hash):
        record = {**_pending(), "tool": "create_prescription_map", "params": {"field_id": "f-1"}}
        self.approvals.create(with_receipt({**record, "input_hash": input_hash}))

    def expire(self):
        """The approval is gone, as after its seven days; its audits are not."""
        if self.kind == "memory":
            del self.approvals._d["apr-1"]
        elif self.kind == "redis_double":
            self.redis.tick(S._DEFAULT_TTL_S)
        else:
            assert self.redis.delete(S._APPROVAL_KEY + "apr-1") == 1
        assert self.approvals.get("apr-1") is None

    def act(self, action, user):
        body = {"approval_id": "apr-1"} if action == "resume" else {"approval": {"id": "apr-1"}}
        headers = {"X-Tenant-Id": "tenant-a", "X-User-Id": user, "X-User-Role": "expert"}
        answer = self.http.post(f"/v1/approvals/{action}", json=body, headers=headers)
        assert answer.status_code == 200, answer.text

    def audits(self):
        records = self.audit.recent(100, tenant_id="tenant-a")
        return [(r["outcome"], r["user_id"], r["timestamp"], r["input_hash"]) for r in records]


@pytest.mark.parametrize("kind", ALL_KINDS)
@pytest.mark.parametrize("changed", ["who", "when", "what"])
@pytest.mark.parametrize("steps", [["approve"], ["deny"], ["approve", "resume"]], ids="-".join)
def test_a_later_decision_under_a_reused_approval_id_has_its_own_audit(
    request, monkeypatch, kind, changed, steps
):
    """Its audit was taken for a retry of the first decision's and was never written."""
    routes = _ApprovalRoutes(request, monkeypatch, kind)
    outcome = {"approve": "approved", "deny": "denied", "resume": "resumed_for_domain_execution"}
    first = ("boss", "2026-12-01T08:00:00Z", "hash-1")
    second = {
        "who": ("other-boss", *first[1:]),
        "when": (first[0], "2026-12-09T08:00:00Z", first[2]),
        "what": (*first[:2], "hash-2"),
    }[changed]
    for user, routes.now, input_hash in (first, second):
        routes.request(input_hash)
        for step in steps:
            for _ in range(3):  # the call and two true retries: one record
                routes.act(step, user)
        routes.expire()
    assert routes.audits() == [
        (outcome[step], *decision) for decision in (first, second) for step in steps
    ]


@pytest.mark.integration
def test_concurrent_retries_of_one_decision_write_one_record(real_redis):
    real_redis.flushdb()
    threads = [
        threading.Thread(
            target=lambda: S.RedisAuditStore(real_redis).append(_decision("tenant-a", "apr-1"))
        )
        for _ in range(12)
    ]
    for thread in threads:
        thread.start()
    for thread in threads:
        thread.join()
    assert _outcomes(S.RedisAuditStore(real_redis), "tenant-a") == ["approved"]


def _pending(approval_id="apr-1"):
    return {"id": approval_id, "tenant_id": "tenant-a", "status": "pending", "input_hash": "h"}


@pytest.mark.parametrize("kind", REDIS_KINDS)
def test_a_transition_recognises_its_own_commit_when_the_reply_is_lost(request, kind, monkeypatch):
    """It answered "lost the race" (409, no audit) for a decision it had itself committed."""
    client = _client(request, kind)
    store = S.RedisApprovalStore(client)
    store.create(_pending())
    _lose_exec_replies(client, monkeypatch, 1)
    decided = {**_pending(), "status": "approved", "decided_by": "boss"}
    assert store.transition("apr-1", "tenant-a", "pending", decided) is True
    assert store.get("apr-1") == decided
    # Another user's decision from the same state is still a lost race.
    other = {**decided, "decided_by": "other"}
    assert store.transition("apr-1", "tenant-a", "pending", other) is False


@pytest.mark.parametrize("kind", REDIS_KINDS)
def test_a_transition_whose_reply_is_lost_does_not_claim_another_users_commit(
    request, kind, monkeypatch
):
    """The connection failed before EXEC ran, and another reviewer decided meanwhile."""
    from redis.exceptions import WatchError

    client = _client(request, kind)
    store = S.RedisApprovalStore(client)
    store.create(_pending())
    mine = {**_pending(), "status": "approved", "decided_by": "boss", "decided_at": "t1"}
    theirs = {**mine, "decided_by": "other"}
    pipeline, unsent = client.pipeline, [True]

    def failing(*args, **kwargs):
        pipe = pipeline(*args, **kwargs)
        if unsent:
            unsent.clear()

            def execute(*a, **k):
                assert S.RedisApprovalStore(client).transition(
                    "apr-1", "tenant-a", "pending", theirs
                )
                raise WatchError("A ConnectionError occurred while watching one or more keys")

            pipe.execute = execute
        return pipe

    monkeypatch.setattr(client, "pipeline", failing)
    assert store.transition("apr-1", "tenant-a", "pending", mine) is False
    assert store.get("apr-1") == theirs


@pytest.mark.parametrize("kind", REDIS_KINDS)
def test_an_approval_whose_reply_is_lost_is_answered_and_audited(request, kind, monkeypatch):
    from fastapi.testclient import TestClient

    from services.ai_agronomist import main as M

    client = _client(request, kind)
    monkeypatch.setattr(M, "_APPROVAL_STORE", S.RedisApprovalStore(client))
    monkeypatch.setattr(M, "_AUDIT_STORE", S.RedisAuditStore(client))
    owner_verifies(monkeypatch)
    record = {**_pending(), "tool": "create_prescription_map", "params": {"field_id": "f-1"}}
    M._APPROVAL_STORE.create(with_receipt(record))
    _lose_exec_replies(client, monkeypatch, 1)
    answer = TestClient(M.app).post(
        "/v1/approvals/approve",
        json={"approval": {"id": "apr-1"}},
        headers={"X-Tenant-Id": "tenant-a", "X-User-Id": "boss", "X-User-Role": "expert"},
    )
    assert answer.status_code == 200, answer.text
    assert _outcomes(M._AUDIT_STORE, "tenant-a") == ["approved"]


# ── an append that gives up says so ──────────────────────────────────────────────────────────
class _AlwaysRaced(RedisTxnDouble):
    """Another writer changes the ledger inside every transaction while ``racing``."""

    racing = True

    def get(self, key):
        value = super().get(key)
        if self.racing and key == S.AUDIT_LEDGER_KEY:
            self._touch(key)
        return value


def test_a_thread_that_never_gets_its_turn_raises_and_the_loss_is_counted(monkeypatch):
    monkeypatch.setattr(S, "_AUDIT_APPEND_BUDGET_S", 0.05)
    store = S.RedisAuditStore(RedisTxnDouble())
    with store._turn, pytest.raises(S.AuditWriteContendedError):
        store.append(_rec("tenant-a", 1))
    assert store.recent(10, tenant_id="tenant-a") == [] and store.usage()["not_written"] == 1


def test_a_thread_waits_for_its_turn():
    store = S.RedisAuditStore(RedisTxnDouble())
    failed = []

    def write():
        try:
            store.append(_rec("tenant-a", 1))
        except S.AuditWriteContendedError as exc:
            failed.append(exc)

    writer = threading.Thread(target=write)
    with store._turn:
        writer.start()
        writer.join(timeout=0.3)
        assert writer.is_alive() and failed == []
    writer.join(timeout=10)
    assert failed == [] and _seqs(store.recent(10, tenant_id="tenant-a")) == [1]


def test_an_append_gives_up_after_about_five_seconds(monkeypatch):
    """A request waits for it: the approval routes answer only after their audit."""
    clock = [100.0]

    def sleep(_seconds):
        clock[0] += 0.25

    fake = SimpleNamespace(monotonic=lambda: clock[0], time=time.time, sleep=sleep)
    monkeypatch.setattr(S, "time", fake)
    with pytest.raises(S.AuditWriteContendedError):
        S.RedisAuditStore(_AlwaysRaced()).append(_rec("tenant-a", 1))
    assert 4 <= clock[0] - 100 <= 6


def test_a_failed_append_is_not_settled_by_a_record_another_writer_stored(monkeypatch):
    """After a lost race nothing of this writer is stored, its failure count included."""
    from redis.exceptions import WatchError

    client = RedisTxnDouble()
    store = S.RedisAuditStore(client)
    monkeypatch.setattr(S, "_AUDIT_APPEND_BUDGET_S", 0.05)
    with store._turn, pytest.raises(S.AuditWriteContendedError):
        store.append(_rec("tenant-a", 1))
    monkeypatch.undo()
    get, reads = client.get, []

    def scripted(key):
        value = get(key)
        if key == S.AUDIT_LEDGER_KEY:
            reads.append(key)
            if len(reads) == 1:
                client._touch(key)  # this attempt loses its race
            elif len(reads) == 2:  # the connection fails; another process audits the same decision
                S.RedisAuditStore(client).append(_decision("tenant-a", "apr-1"))
                raise WatchError("A ConnectionError occurred while watching one or more keys")
        return value

    monkeypatch.setattr(client, "get", scripted)
    store.append(_decision("tenant-a", "apr-1"))
    assert _outcomes(store, "tenant-a") == ["approved"]
    assert S.RedisAuditStore(client).usage()["not_written"] == 0  # not in the ledger yet
    assert store.usage()["not_written"] == 1


def test_a_writer_that_never_wins_raises_and_the_loss_is_counted(monkeypatch, caplog):
    monkeypatch.setattr(S, "_AUDIT_APPEND_BUDGET_S", 0.05)
    client = _AlwaysRaced()
    store = S.RedisAuditStore(client)
    started = time.monotonic()
    with caplog.at_level("ERROR", logger="ai_agronomist.agent_stores"):
        for seq in range(2):
            with pytest.raises(S.AuditWriteContendedError):
                store.append(_rec("tenant-a", seq))
    assert time.monotonic() - started < 2
    assert store.recent(10, tenant_id="tenant-a") == []
    assert store.usage()["not_written"] == 2
    assert sum("was not written" in r.getMessage() for r in caplog.records) == 2

    client.racing = False
    store.append(_rec("tenant-a", 2))
    # Stored in the ledger now, so every process reads it, and counted once.
    assert store.usage()["not_written"] == 2
    assert S.RedisAuditStore(client).usage()["not_written"] == 2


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
    owner_verifies(monkeypatch)
    client = TestClient(M.app)

    def approve():
        return client.post(
            "/v1/approvals/approve", json={"approval": {"id": "apr-1"}}, headers=headers
        )

    former = as_advisor(lambda rules: [r for r in rules if r != "~sahool:agent:audit:*"])
    monkeypatch.setattr(M, "_APPROVAL_STORE", S.RedisApprovalStore(former))
    monkeypatch.setattr(M, "_AUDIT_STORE", S.RedisAuditStore(former))
    M._APPROVAL_STORE.create(with_receipt(record))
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


@pytest.mark.parametrize("kind", REDIS_KINDS)
def test_the_newest_records_are_read_in_pages(request, kind, monkeypatch):
    """ADR-0054 item 10: no reply holds more than a page of records."""
    client = _client(request, kind)
    store = S.RedisAuditStore(client, max_records=300)
    ticks = iter(range(1000, 2000))  # the two lists in one known order
    monkeypatch.setattr(S, "_now", lambda: next(ticks))
    for seq in range(150):
        store.append(_rec("tenant-a", seq))
        store.append({**_decision("tenant-a", f"apr-{seq}"), "seq": 150 + seq})
    store.append(_rec("tenant-b", 999))
    lrange, sizes = client.lrange, []

    def measured(key, start, end):
        reply = lrange(key, start, end)
        sizes.append(len(reply))
        return reply

    monkeypatch.setattr(client, "lrange", measured)
    newest = [n for seq in range(150) for n in (seq, 150 + seq)]
    for limit in (1, 63, 64, 65, 127, 170, 300, 1000):
        assert _seqs(store.recent(limit, tenant_id="tenant-a")) == newest[-limit:], limit
    assert max(sizes) == S._AUDIT_PAGE


@pytest.mark.parametrize("written", [1, 63, 64, 200])
def test_records_written_during_a_read_neither_repeat_nor_hide_any(monkeypatch, written):
    client = RedisTxnDouble()
    store = S.RedisAuditStore(client, max_records=1000)
    for seq in range(150):
        store.append(_rec("tenant-a", seq))
    lrange, pages = client.lrange, []

    def interrupted(key, start, end):
        reply = lrange(key, start, end)
        if key == S.audit_key("tenant-a"):
            pages.append(key)
            if len(pages) <= 2:  # another process appends after each of the first two pages
                for n in range(written):
                    row = {"seq": 1000 + n, "audit_id": f"other-{len(pages)}-{n}"}
                    client.rpush(key, json.dumps({**row, "recorded_at": 1e12}))
        return reply

    monkeypatch.setattr(client, "lrange", interrupted)
    assert _seqs(store.recent(140, tenant_id="tenant-a")) == list(range(10, 150))


def test_a_list_cut_short_during_a_read_gives_what_was_read(monkeypatch):
    """The bound drops the oldest records first: what is gone is older than all that was read."""
    client = RedisTxnDouble()
    store = S.RedisAuditStore(client, max_records=300)
    for seq in range(150):
        store.append(_rec("tenant-a", seq))
    key = S.audit_key("tenant-a")
    lrange, cuts = client.lrange, iter([100])

    def cut(name, start, end):
        reply = lrange(name, start, end)
        if name == key and (oldest := next(cuts, 0)):
            client.ltrim(key, oldest, -1)
        return reply

    monkeypatch.setattr(client, "lrange", cut)
    assert _seqs(store.recent(140, tenant_id="tenant-a")) == list(range(86, 150))
