"""EVD-03: the agent audit trail is one rolling window per tenant.

All tenants used to share one Redis list (``sahool:agent:audit``) trimmed with LTRIM to the
newest N records, so one tenant's volume pushed another tenant's audit records out. Each tenant
now has its own list (``sahool:agent:audit:<tenant>``) with its own cap; the in-memory store
keeps the same partition. Reads return one tenant's records only. The former shared list is
not deleted: it stays readable (filtered by tenant) and loses one entry per append until empty.

Backends: the in-memory store, the repository's Redis transaction double
(``tests_v9/redis_txn_double.py``) and, when ``redis-server`` is installed, a real Redis
started for the test (marked ``integration``).
"""

from __future__ import annotations

import json
import shutil
import socket
import subprocess
import sys
import time
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
if str(ROOT) not in sys.path:
    sys.path.insert(0, str(ROOT))

from services.ai_agronomist import agent_stores as S  # noqa: E402
from tests_v9.redis_txn_double import RedisTxnDouble  # noqa: E402

CAP = 5


@pytest.fixture(scope="module")
def real_redis(tmp_path_factory):
    binary = shutil.which("redis-server")
    if binary is None:
        pytest.skip("redis-server is not installed")
    redis = pytest.importorskip("redis")
    with socket.socket() as probe:
        probe.bind(("127.0.0.1", 0))
        port = probe.getsockname()[1]
    workdir = tmp_path_factory.mktemp("redis")
    proc = subprocess.Popen(  # noqa: S603 — a local test server on a loopback port
        [
            binary,
            "--port",
            str(port),
            "--bind",
            "127.0.0.1",
            "--save",
            "",
            "--appendonly",
            "no",
            "--dir",
            str(workdir),
        ],
        stdout=subprocess.DEVNULL,
        stderr=subprocess.DEVNULL,
    )
    client = redis.Redis(host="127.0.0.1", port=port)
    for _ in range(100):
        try:
            client.ping()
            break
        except redis.ConnectionError:
            time.sleep(0.05)
    else:
        proc.kill()
        pytest.skip("redis-server did not start")
    yield client
    client.close()
    proc.terminate()
    proc.wait(timeout=10)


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


@pytest.mark.parametrize(
    "kind", ["redis_double", pytest.param("redis_real", marks=pytest.mark.integration)]
)
def test_former_shared_list_stays_readable_and_drains_one_entry_per_append(request, kind):
    client = RedisTxnDouble() if kind == "redis_double" else request.getfixturevalue("real_redis")
    if kind == "redis_real":
        client.flushdb()
    # Entries written by the previous version: one shared list, all tenants mixed.
    for seq, tenant in enumerate(["tenant-a", "tenant-b", "tenant-a", "tenant-b"]):
        client.rpush("sahool:agent:audit", json.dumps(_rec(tenant, seq)))
    store = S.RedisAuditStore(client, max_records=CAP)

    assert _seqs(store.recent(100, tenant_id="tenant-a")) == [0, 2]
    assert _seqs(store.recent(100, tenant_id="tenant-b")) == [1, 3]

    store.append(_rec("tenant-a", 10))
    # Old entries come before new ones; the oldest shared entry (seq 0) has aged out.
    assert _seqs(store.recent(100, tenant_id="tenant-a")) == [2, 10]
    assert _seqs(store.recent(1, tenant_id="tenant-a")) == [10]
    assert _seqs(store.recent(100, tenant_id="tenant-b")) == [1, 3]

    for seq in range(11, 14):
        store.append(_rec("tenant-a", seq))
    assert _seqs(store.recent(100, tenant_id="tenant-b")) == []
    assert _seqs(store.recent(100, tenant_id="tenant-a")) == [10, 11, 12, 13]
    if kind == "redis_real":
        assert client.exists("sahool:agent:audit") == 0  # Redis removed the emptied list
    else:
        assert client.lists.get("sahool:agent:audit", []) == []
