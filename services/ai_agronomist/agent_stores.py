"""Agent approval/audit stores (V58.2) — swappable, persistent-ready, fail-safe.

v61.5 kept chat approvals/audits in process memory (lost on restart, not multi-worker
safe). This module makes the store a **pluggable backend** so production can persist to
Redis/DB without touching the harness contract:

- default ``memory`` (``InMemory*Store``) — always available, offline.
- ``redis`` (``Redis*Store``) — selected by ``SAHOOL_AGENT_STORE_BACKEND=redis`` +
  ``SAHOOL_AGENT_REDIS_URL``/``REDIS_URL``; **fails safe to memory** when redis is
  unavailable (no lib / unreachable). redis is imported lazily — never at module load.

Approvals are create-once: ``create`` never overwrites an existing id, and the only way a
record changes is ``transition`` (pending -> approved/denied), atomic in both backends. The
audit store is strictly append. Records carry tenant_id/user_id/session_id/tool/params/input_hash/
provider/model/outcome/timestamp for forensic replay.
"""

from __future__ import annotations

import hashlib
import json
import logging
import os
import random
import secrets
import threading
import time
from collections import deque
from collections.abc import Callable, Iterator
from contextlib import contextmanager, suppress
from copy import deepcopy
from typing import Any, Protocol, runtime_checkable
from urllib.parse import quote

logger = logging.getLogger("ai_agronomist.agent_stores")

_APPROVAL_KEY = "sahool:agent:approval:"
_APPROVAL_PENDING_SET = "sahool:agent:approvals:pending"
# EVD-03 — the audit trail is one rolling list per tenant: ``_AUDIT_TENANT_PREFIX + <tenant>``.
# ``_AUDIT_LIST`` is the former shared list. It is no longer appended to; it stays readable, and
# leaves by the same total bound and expiry as the tenant lists (see ``_AuditLedger``).
_AUDIT_LIST = "sahool:agent:audit"
_AUDIT_TENANT_PREFIX = "sahool:agent:audit:"
# Records with no tenant_id go to their own list. Percent-encoding writes ``%`` only before two
# hex digits, so ``%none`` cannot be the encoding of any tenant id (``~`` could: quote keeps it).
_AUDIT_UNSCOPED = "%none"
# Size accounting of every audit list (JSON, see ``_AuditLedger``). No tenant id encodes to it.
AUDIT_LEDGER_KEY = _AUDIT_TENANT_PREFIX + "%ledger"
_DEFAULT_TTL_S = 7 * 24 * 3600  # pending approvals expire after a week if never decided.
SCOUTING_DRAFT_FIELD = "scouting_draft"
SCOUTING_DRAFT_SEAL_FIELD = "scouting_draft_seal"
SCOUTING_DRAFT_FIELDS = (SCOUTING_DRAFT_FIELD, SCOUTING_DRAFT_SEAL_FIELD)
SCOUTING_DRAFT_ISSUER = "field-management-service"

# The audit trail is a rolling window: only the newest records are kept (both backends),
# and a bulky value (``result``, ``params``) is replaced by a digest summary.
DEFAULT_AUDIT_MAX_RECORDS = 1_000  # per tenant
AUDIT_FIELD_MAX_BYTES = 2048
# All audit lists together. ``sahool-redis-state`` holds 256 MiB, never evicts, and also holds
# the JWT revocations: a cap per tenant alone let ~29 tenants fill it (ADR-0054).
DEFAULT_AUDIT_MAX_TOTAL_BYTES = 16 * 1024 * 1024
# A list with no append for this long is dropped, and the loss counted and logged. Redis's own
# expiry comes a day later: it only cleans up when no advisor is left to do it.
DEFAULT_AUDIT_TTL_S = 90 * 24 * 3600
_AUDIT_REDIS_EXPIRY_MARGIN_S = 24 * 3600
# What one list is charged beyond its records. Redis needs a few hundred bytes; the rest limits
# how many lists (so how large a ledger) the total bound admits: under 4,096 at the default.
_AUDIT_LIST_OVERHEAD = 4096
_AUDIT_CAS_ATTEMPTS = 60
_AUDIT_DROP_REASONS = ("tenant_cap", "total_bytes", "expired")


def audit_tenant(record_or_tenant: dict[str, Any] | str | None) -> str:
    """The tenant that owns an audit record (``""`` when the record names none)."""
    if isinstance(record_or_tenant, dict):
        record_or_tenant = record_or_tenant.get("tenant_id")
    return str(record_or_tenant or "").strip()


def audit_key(tenant_id: str | None) -> str:
    """Redis list holding one tenant's audit trail.

    The tenant id is percent-encoded (``:``, ``*`` and ``%`` included), so no tenant id can
    name another tenant's list or the unscoped one, and no key nests under another. An id that
    is not valid Unicode (a lone surrogate) has no encoding: ``InvalidAuditTenantError``.
    """
    tenant = audit_tenant(tenant_id)
    if not tenant:
        return _AUDIT_TENANT_PREFIX + _AUDIT_UNSCOPED
    try:
        return _AUDIT_TENANT_PREFIX + quote(tenant, safe="-_.")
    except UnicodeEncodeError:
        raise InvalidAuditTenantError("audit tenant id is not valid Unicode") from None


def _positive_setting(explicit: int | None, env_name: str, default: int) -> int:
    if explicit is not None and explicit > 0:
        return int(explicit)
    try:
        value = int(os.getenv(env_name, ""))
    except ValueError:
        return default
    return value if value > 0 else default


def _now() -> float:
    return time.time()


def _bounded_value(value: Any) -> Any:
    """``value`` itself when small; otherwise a fixed-size summary with its digest."""
    try:
        raw = json.dumps(value, ensure_ascii=False, sort_keys=True, default=str).encode("utf-8")
    except (TypeError, ValueError):  # circular/unsortable keys — keep a marker, not the value
        return {"truncated": True, "unserializable": True}
    if len(raw) <= AUDIT_FIELD_MAX_BYTES:
        return value
    summary: dict[str, Any] = {
        "truncated": True,
        "bytes": len(raw),
        "sha256": hashlib.sha256(raw).hexdigest(),
    }
    if isinstance(value, dict):
        summary["keys"] = sorted(str(k)[:64] for k in value)[:32]
    return summary


def summarize_audit_record(record: dict[str, Any]) -> dict[str, Any]:
    """Copy of ``record`` with every bulky value (``result``, ``params``) reduced to a summary.

    ``tenant_id`` stays as it is: it names the list, and ``audit_key`` has already accepted it.
    """
    return {k: v if k == "tenant_id" else _bounded_value(v) for k, v in record.items()}


class InvalidAuditTenantError(ValueError):
    """The tenant id cannot name an audit list; nothing was read or written."""


class AuditWriteContendedError(RuntimeError):
    """Other writers kept changing the audit ledger; this record was not written."""


def _audit_record_charge(payload: bytes | str) -> int:
    """Bytes one stored record is charged: an upper bound of what Redis allocates for it."""
    size = len(payload if isinstance(payload, bytes) else payload.encode("utf-8"))
    return size + size // 4 + 64  # allocator size classes round up by at most a quarter


#: ``read(key, start, end)`` -> stored records, oldest first, ``end`` inclusive (``LRANGE``).
_AuditReader = Callable[[str, int, int], "list[Any]"]


class _AuditLedger:
    """Size of every audit list, so that all of them together have one byte limit.

    ``lists`` maps the part of the key after ``sahool:agent:audit`` (``""`` is the former shared
    list) to ``[records, charged bytes, last append]``. ``plan`` accounts one append and returns
    how many of its oldest records each list loses for it:

    - ``expired``: a list with no append for the TTL is dropped;
    - ``tenant_cap``: the writer's own list keeps its newest ``max_records``;
    - ``total_bytes``: while the sum is over the limit the largest list loses its oldest record,
      so a tenant below the others' share is never trimmed for their volume.

    ``dropped`` counts every lost record by reason and is stored with the ledger.
    """

    def __init__(self, raw: Any = None) -> None:
        self.lists: dict[str, list[Any]] = {}
        self.dropped = dict.fromkeys(_AUDIT_DROP_REASONS, 0)
        if raw:
            try:
                data = json.loads(raw)
                self.lists = {
                    str(k): [int(n), int(size), float(at)]
                    for k, (n, size, at) in data.get("lists", {}).items()
                }
                for reason in _AUDIT_DROP_REASONS:
                    self.dropped[reason] = int(data.get("dropped", {}).get(reason, 0))
            except (AttributeError, TypeError, ValueError):
                # Each list is measured again at its next append; until then its Redis expiry
                # is what bounds it.
                logger.error("agent audit ledger is unreadable and is being rebuilt")
                self.lists = {}

    def to_json(self) -> str:
        return json.dumps({"lists": self.lists, "dropped": self.dropped}, separators=(",", ":"))

    def usage(self) -> dict[str, Any]:
        return {
            "lists": len(self.lists),
            "records": sum(entry[0] for entry in self.lists.values()),
            "bytes": sum(entry[1] for entry in self.lists.values()),
            "dropped": dict(self.dropped),
        }

    def _adopt(self, key: str, read: _AuditReader, now: float) -> None:
        """Measure a stored list the ledger does not know (the shared one, or a lost ledger)."""
        name = key[len(_AUDIT_LIST) :]
        if name not in self.lists and (stored := read(key, 0, -1)):
            charge = sum(_audit_record_charge(r) for r in stored)
            self.lists[name] = [len(stored), charge + _AUDIT_LIST_OVERHEAD + 4 * len(key), now]

    def plan(
        self,
        key: str,
        payload: bytes,
        read: _AuditReader,
        *,
        max_records: int,
        max_total: int,
        ttl_s: int,
        now: float,
    ) -> dict[str, int]:
        lists = self.lists
        own = key[len(_AUDIT_LIST) :]
        lost: dict[str, int] = {}
        heads: dict[str, deque[int]] = {}

        def forget(name: str, count: int, reason: str) -> None:
            lost[name] = lost.get(name, 0) + count
            self.dropped[reason] += count

        def drop_oldest(name: str, reason: str) -> None:
            entry = lists[name]
            head = heads.setdefault(name, deque())
            if not head:
                start = lost.get(name, 0)
                stored = read(_AUDIT_LIST + name, start, start + 31)
                head.extend(_audit_record_charge(r) for r in stored)
            forget(name, 1, reason)
            entry[0] -= 1
            entry[1] -= head.popleft() if head else 0
            if entry[0] <= 0:
                del lists[name]

        self._adopt(_AUDIT_LIST, read, now)
        for name in [n for n, entry in lists.items() if entry[2] + ttl_s <= now]:
            forget(name, lists.pop(name)[0], "expired")
        if own not in lost:
            self._adopt(key, read, now)
        while own in lists and lists[own][0] >= max_records:
            drop_oldest(own, "tenant_cap")

        entry = lists.setdefault(own, [0, _AUDIT_LIST_OVERHEAD + 4 * len(key), now])
        entry[0] += 1
        entry[1] += _audit_record_charge(payload)
        entry[2] = max(entry[2], now)
        total = sum(e[1] for e in lists.values())
        while total > max_total:
            # The record being written is never the one dropped for it.
            victims = [n for n, e in lists.items() if n != own or e[0] > 1]
            if not victims:
                break
            victim = max(victims, key=lambda n: (lists[n][1], n == own, -lists[n][2]))
            before = lists[victim][1]
            drop_oldest(victim, "total_bytes")
            total -= before - (lists[victim][1] if victim in lists else 0)
        return {_AUDIT_LIST + name: count for name, count in lost.items()}


def _log_audit_drops(before: dict[str, int], ledger: _AuditLedger) -> None:
    """One line per append that lost records; the counters in the ledger are always exact.

    A tenant at its cap loses one record on every append, so that alone is logged for the first
    record and then once per hundred.
    """
    now = ledger.dropped
    lost = {reason: now[reason] - before[reason] for reason in _AUDIT_DROP_REASONS}
    cap_milestone = before["tenant_cap"] == 0 or (
        now["tenant_cap"] // 100 > before["tenant_cap"] // 100
    )
    if lost["total_bytes"] or lost["expired"] or (lost["tenant_cap"] and cap_milestone):
        usage = ledger.usage()
        logger.warning(
            "agent audit records dropped: %s (since the ledger began: %s; %d lists, %d bytes)",
            " ".join(f"{reason}={count}" for reason, count in lost.items()),
            " ".join(f"{reason}:{count}" for reason, count in now.items()),
            usage["lists"],
            usage["bytes"],
        )


class ApprovalExistsError(Exception):
    """``create`` found a record under this approval id; nothing was written.

    Approvals are create-once: an existing record (pending or decided) is never overwritten, so
    a second create cannot replace another chat's request or re-open a decided one.
    """


class ApprovalWriteUnconfirmedError(Exception):
    """Redis did not confirm the outcome of the create transaction."""


def _status_is_pending(record: dict[str, Any]) -> bool:
    return str(record.get("status") or "").startswith("pending")


def is_scoped_draft(record: dict[str, Any]) -> bool:
    # The actor is assigned by the server, including for legacy advisor approvals.
    return record.get("actor") == SCOUTING_DRAFT_ISSUER


def _transition_allowed(
    stored: dict[str, Any] | None,
    approval_id: str,
    tenant_id: str,
    expected_status: str,
    new_record: dict[str, Any],
) -> bool:
    """The stored record is the one being decided, in the state the decision was taken from.

    Refused unless: the record exists, the decided record names the same id, the stored status
    is ``expected_status``, and the stored ``tenant_id`` and ``input_hash`` equal both the caller's
    tenant and the decided record's (so a record replaced or re-hashed in between is not decided).
    """
    if not stored or str(new_record.get("id") or "") != approval_id:
        return False
    if str(stored.get("status") or "") != str(expected_status):
        return False
    stored_tenant = str(stored.get("tenant_id") or "")
    if not stored_tenant or stored_tenant != str(tenant_id):
        return False
    if str(new_record.get("tenant_id") or "") != stored_tenant:
        return False
    if stored.get("input_hash") != new_record.get("input_hash"):
        return False
    # Draft authority is issued only when the record is created. None of the decision
    # transitions may introduce, remove, or replace its scope and issuer seal.
    if any(
        (field in stored) != (field in new_record) or stored.get(field) != new_record.get(field)
        for field in SCOUTING_DRAFT_FIELDS
    ):
        return False
    if not is_scoped_draft(stored):
        return not is_scoped_draft(new_record)
    if any(
        stored.get(field) != new_record.get(field)
        for field in ("requested_by", "actor", "tool", "params", "capability", "risk")
    ):
        return False
    status = new_record.get("status")
    reviewer = new_record.get("decided_by")
    if not reviewer or not new_record.get("decided_at"):
        return False
    if expected_status == "pending":
        return status == "denied" or (
            status == "approved" and reviewer != stored.get("requested_by")
        )
    return (
        expected_status == "approved"
        and status == "resumed"
        and new_record.get("decided_at") == stored.get("decided_at")
        and bool(new_record.get("resumed_at"))
        and reviewer == stored.get("decided_by") == new_record.get("resumed_by")
    )


@runtime_checkable
class ApprovalStore(Protocol):
    def create(self, request: dict[str, Any]) -> None: ...
    def transition(
        self,
        approval_id: str,
        tenant_id: str,
        expected_status: str,
        new_record: dict[str, Any],
    ) -> bool: ...
    def get(self, approval_id: str) -> dict[str, Any] | None: ...
    def list_pending(self) -> list[dict[str, Any]]: ...


@runtime_checkable
class AuditStore(Protocol):
    """Append-only audit trail, kept as one rolling window per tenant.

    ``recent`` returns the newest records of one tenant only (``tenant_id=None``: records that
    named no tenant). No call returns another tenant's records. ``usage`` reports the size of
    the whole trail and how many old records were dropped, by reason.
    """

    def append(self, record: dict[str, Any]) -> None: ...
    def recent(self, limit: int = 100, *, tenant_id: str | None = None) -> list[dict[str, Any]]: ...
    def usage(self) -> dict[str, Any]: ...


# ── in-memory (default) ─────────────────────────────────────────────────────
class InMemoryApprovalStore:
    """Process-local store. One lock serialises create and transition (same rules as Redis)."""

    def __init__(self) -> None:
        self._d: dict[str, dict[str, Any]] = {}
        self._lock = threading.Lock()

    def create(self, request: dict[str, Any]) -> None:
        aid = str(request.get("id") or "")
        if not aid:
            raise ValueError("approval id required")
        with self._lock:
            if aid in self._d:
                raise ApprovalExistsError(aid)
            self._d[aid] = deepcopy(request)

    def transition(
        self,
        approval_id: str,
        tenant_id: str,
        expected_status: str,
        new_record: dict[str, Any],
    ) -> bool:
        aid = str(approval_id or "")
        with self._lock:
            if not _transition_allowed(
                self._d.get(aid), aid, tenant_id, expected_status, new_record
            ):
                return False
            self._d[aid] = deepcopy(new_record)
            return True

    def get(self, approval_id: str) -> dict[str, Any] | None:
        with self._lock:
            v = self._d.get(str(approval_id or ""))
            return deepcopy(v) if v else None

    def list_pending(self) -> list[dict[str, Any]]:
        with self._lock:
            return [deepcopy(v) for v in self._d.values() if _status_is_pending(v)]


class _AuditLimits:
    """Settings shared by both audit backends (explicit value, then environment, then default)."""

    def __init__(
        self,
        max_records: int | None = None,
        max_total_bytes: int | None = None,
        ttl_s: int | None = None,
    ) -> None:
        self._max = _positive_setting(
            max_records, "SAHOOL_AGENT_AUDIT_MAX_RECORDS", DEFAULT_AUDIT_MAX_RECORDS
        )
        self._max_total = _positive_setting(
            max_total_bytes, "SAHOOL_AGENT_AUDIT_MAX_TOTAL_BYTES", DEFAULT_AUDIT_MAX_TOTAL_BYTES
        )
        self._ttl = _positive_setting(ttl_s, "SAHOOL_AGENT_AUDIT_TTL_SECONDS", DEFAULT_AUDIT_TTL_S)

    def _plan(
        self, ledger: _AuditLedger, key: str, payload: bytes, read: _AuditReader
    ) -> dict[str, int]:
        return ledger.plan(
            key,
            payload,
            read,
            max_records=self._max,
            max_total=self._max_total,
            ttl_s=self._ttl,
            now=_now(),
        )


def _audit_payload(record: dict[str, Any]) -> bytes:
    summary = summarize_audit_record(record)
    return json.dumps(summary, ensure_ascii=False, default=str).encode("utf-8")


class InMemoryAuditStore(_AuditLimits):
    """The Redis store's lists and limits, in process memory."""

    def __init__(
        self,
        max_records: int | None = None,
        max_total_bytes: int | None = None,
        ttl_s: int | None = None,
    ) -> None:
        super().__init__(max_records, max_total_bytes, ttl_s)
        self._by_key: dict[str, list[bytes]] = {}
        self._ledger = _AuditLedger()
        self._lock = threading.Lock()

    def _read(self, key: str, start: int, end: int) -> list[bytes]:
        return self._by_key.get(key, [])[start : None if end == -1 else end + 1]

    def append(self, record: dict[str, Any]) -> None:
        key = audit_key(audit_tenant(record))
        payload = _audit_payload(record)
        with self._lock:
            before = dict(self._ledger.dropped)
            for name, count in self._plan(self._ledger, key, payload, self._read).items():
                del self._by_key[name][:count]
                if not self._by_key[name]:
                    del self._by_key[name]
            self._by_key.setdefault(key, []).append(payload)
            _log_audit_drops(before, self._ledger)

    def recent(self, limit: int = 100, *, tenant_id: str | None = None) -> list[dict[str, Any]]:
        key = audit_key(tenant_id)
        if limit <= 0:
            return []
        with self._lock:
            records = self._by_key.get(key, [])[-limit:]
        return [json.loads(r) for r in records]

    def usage(self) -> dict[str, Any]:
        with self._lock:
            return self._ledger.usage()


# ── redis (gated scaffold; fail-safe) ───────────────────────────────────────
class RedisApprovalStore:
    """Create and decide approvals with WATCH/MULTI/EXEC.

    No Lua: the compose ACL user has no ``EVAL``. A decision keeps the record's remaining TTL
    (``SET ... KEEPTTL XX``, Redis >= 6.0) and moves the id out of the pending set in the same
    ``MULTI``; a concurrent write to the record between ``WATCH`` and ``EXEC`` aborts it.
    """

    def __init__(self, client: Any, ttl_s: int = _DEFAULT_TTL_S) -> None:
        self._c = client
        self._ttl = ttl_s

    def create(self, request: dict[str, Any]) -> None:
        aid = str(request.get("id") or "")
        if not aid:
            raise ValueError("approval id required")
        payload = json.dumps(request, ensure_ascii=False)
        key = _APPROVAL_KEY + aid
        with self._c.pipeline(transaction=True) as pipe:
            pipe.watch(key)
            if pipe.get(key) is not None:
                pipe.unwatch()
                raise ApprovalExistsError(aid)
            pipe.multi()
            pipe.set(key, payload, nx=True, ex=self._ttl)
            if _status_is_pending(request):
                pipe.sadd(_APPROVAL_PENDING_SET, aid)
            try:
                replies = pipe.execute()
            except Exception as exc:  # noqa: BLE001 — a lost EXEC reply can follow a commit
                raise ApprovalWriteUnconfirmedError(aid) from exc
        if not replies or not replies[0]:
            raise ApprovalExistsError(aid)

    def transition(
        self,
        approval_id: str,
        tenant_id: str,
        expected_status: str,
        new_record: dict[str, Any],
    ) -> bool:
        """``True`` only if this call moved the record; ``False`` on a lost race or a mismatch.

        Redis errors (connection, NOPERM) propagate: the caller cannot tell whether it decided.
        """
        aid = str(approval_id or "")
        key = _APPROVAL_KEY + aid
        payload = json.dumps(new_record, ensure_ascii=False)
        with self._c.pipeline(transaction=True) as pipe:
            try:
                pipe.watch(key)
                raw = pipe.get(key)
                stored = json.loads(raw) if raw else None
                if not _transition_allowed(stored, aid, tenant_id, expected_status, new_record):
                    pipe.unwatch()
                    return False
                pipe.multi()
                # XX: an expired record is not recreated. KEEPTTL: the original expiry stays.
                pipe.set(key, payload, xx=True, keepttl=True)
                if _status_is_pending(new_record):
                    pipe.sadd(_APPROVAL_PENDING_SET, aid)
                else:
                    pipe.srem(_APPROVAL_PENDING_SET, aid)
                replies = pipe.execute()
            except _watch_error_types():
                return False
        return bool(replies and replies[0])

    def get(self, approval_id: str) -> dict[str, Any] | None:
        raw = self._c.get(_APPROVAL_KEY + str(approval_id or ""))
        return json.loads(raw) if raw else None

    def list_pending(self) -> list[dict[str, Any]]:
        out: list[dict[str, Any]] = []
        for aid in self._c.smembers(_APPROVAL_PENDING_SET) or []:
            rec = self.get(aid.decode() if isinstance(aid, bytes) else str(aid))
            if rec and _status_is_pending(rec):
                out.append(rec)
        return out


def _watch_error_types() -> tuple[type[BaseException], ...]:
    """``redis.WatchError`` when redis-py is installed (imported lazily, like the client)."""
    try:
        from redis.exceptions import WatchError
    except ImportError:  # pragma: no cover - a Redis store is only built when redis imports
        return (_NoWatchError,)
    return (WatchError,)


class _NoWatchError(Exception):
    """Placeholder that is never raised (redis-py absent)."""


class RedisAuditStore(_AuditLimits):
    """One rolling list per tenant (``audit_key``), all of them inside one byte limit.

    A record, the trims it causes and the ledger (``_AuditLedger``) are written in one ``MULTI``
    under a ``WATCH`` on the ledger; a writer that loses the race plans again from the new
    ledger. The former shared list ``_AUDIT_LIST`` is never appended to: ``recent`` returns a
    tenant's records in it before its new ones until the total bound or the expiry drops them.
    """

    def __init__(
        self,
        client: Any,
        max_records: int | None = None,
        max_total_bytes: int | None = None,
        ttl_s: int | None = None,
    ) -> None:
        super().__init__(max_records, max_total_bytes, ttl_s)
        self._c = client

    def append(self, record: dict[str, Any]) -> None:
        key = audit_key(audit_tenant(record))
        payload = _audit_payload(record)
        for attempt in range(_AUDIT_CAS_ATTEMPTS):
            with self._c.pipeline(transaction=True) as pipe:
                try:
                    pipe.watch(AUDIT_LEDGER_KEY)
                    ledger = _AuditLedger(pipe.get(AUDIT_LEDGER_KEY))
                    before = dict(ledger.dropped)
                    trims = self._plan(ledger, key, payload, pipe.lrange)
                    pipe.multi()
                    for name, count in trims.items():
                        pipe.ltrim(name, count, -1)
                    pipe.rpush(key, payload)
                    pipe.expire(key, self._ttl + _AUDIT_REDIS_EXPIRY_MARGIN_S)
                    pipe.set(AUDIT_LEDGER_KEY, ledger.to_json())
                    pipe.execute()
                except _watch_error_types():
                    ledger = None
            if ledger is not None:
                _log_audit_drops(before, ledger)
                return
            time.sleep(random.uniform(0, 0.002 * min(attempt + 1, 20)))  # noqa: S311 — jitter
        raise AuditWriteContendedError("the audit ledger kept changing; record not written")

    def recent(self, limit: int = 100, *, tenant_id: str | None = None) -> list[dict[str, Any]]:
        key = audit_key(tenant_id)
        if limit <= 0:
            return []
        tenant = audit_tenant(tenant_id)
        legacy = [
            record
            for record in (json.loads(r) for r in self._c.lrange(_AUDIT_LIST, 0, -1) or [])
            if audit_tenant(record) == tenant
        ]
        raw = self._c.lrange(key, -limit, -1) or []
        return (legacy + [json.loads(r) for r in raw])[-limit:]

    def usage(self) -> dict[str, Any]:
        """Lists, records, charged bytes, and the records dropped so far by reason."""
        return _AuditLedger(self._c.get(AUDIT_LEDGER_KEY)).usage()


def _production_mode() -> bool:
    return os.getenv("SAHOOL_ENV", os.getenv("ENV", "")).strip().lower() in {
        "prod",
        "production",
    }


def _redis_client_or_none(*, socket_timeout: float = 1.0) -> Any | None:
    backend = os.getenv("SAHOOL_AGENT_STORE_BACKEND", "memory").strip().lower()
    if backend != "redis":
        allow_mem = os.getenv("SAHOOL_ALLOW_INMEMORY_AGENT_STORE", "").strip().lower() in {
            "1",
            "true",
            "yes",
        }
        if _production_mode() and not allow_mem:
            raise RuntimeError(
                "in-memory agent store is forbidden in production; set SAHOOL_AGENT_STORE_BACKEND=redis "
                "or explicitly opt in via SAHOOL_ALLOW_INMEMORY_AGENT_STORE=true"
            )
        return None
    url = os.getenv("SAHOOL_AGENT_REDIS_URL") or os.getenv("REDIS_URL")
    if not url:
        # H3: in production a requested Redis backend that cannot be satisfied must
        # fail closed (raise), so pending approvals/audit are never silently lost on
        # restart. Only outside production is the in-process store still permitted.
        msg = "redis backend requested but no redis URL"
        if _production_mode():
            raise RuntimeError(msg)
        logger.warning("%s — falling back to memory", msg)
        return None
    try:
        import redis

        client = redis.from_url(url, socket_connect_timeout=1, socket_timeout=socket_timeout)
        client.ping()
        return client
    except Exception as exc:  # noqa: BLE001 — خارج الإنتاج: أيّ خلل ⇒ سقوط آمن للذاكرة
        msg = f"redis agent store unavailable ({type(exc).__name__})"
        if _production_mode():
            raise RuntimeError(msg) from exc
        logger.warning("%s — falling back to memory", msg)
        return None


def _log_selected_backend(kind: str, client: Any | None) -> None:
    """One startup line saying which store was chosen, readable from deploy logs.

    A successful Redis connection was silent: only a failure logged, so "connected to Redis"
    and "configured for memory" looked the same in the logs. Logged at WARNING because the
    service configures no logging and uvicorn only configures its own loggers, so an INFO
    line here would be dropped. The Redis URL is a secret and is never logged.
    """
    requested = os.getenv("SAHOOL_AGENT_STORE_BACKEND", "memory").strip().lower() or "memory"
    selected = "redis" if client is not None else "memory"
    logger.warning(
        "agent %s store selected: backend=%s requested=%s production=%s",
        kind,
        selected,
        requested,
        _production_mode(),
    )


def build_approval_store() -> ApprovalStore:
    client = _redis_client_or_none()
    _log_selected_backend("approval", client)
    return RedisApprovalStore(client) if client is not None else InMemoryApprovalStore()


def build_audit_store() -> AuditStore:
    client = _redis_client_or_none()
    _log_selected_backend("audit", client)
    return RedisAuditStore(client) if client is not None else InMemoryAuditStore()


def store_backend_name() -> str:
    return "redis" if _redis_client_or_none() is not None else "memory"


_ADVISOR_REQUEST_KEY = "sahool:agent:request:"
_ADVISOR_RESPONSE_TTL_S = 30 * 24 * 3600
# A pre-effect lease outlasts the whole 110-second request budget.
_ADVISOR_RESERVATION_LEASE_S = 600
# Reserve space on the shared, non-evicting Redis instance for approvals and auth state.
_ADVISOR_RESPONSE_MAX_BYTES = 256 * 1024
_ADVISOR_SHARDS = 64
_ADVISOR_SHARD_ENTRIES = 128
_ADVISOR_SHARD_RESPONSE_BYTES = 512 * 1024
_ADVISOR_AOF_TIMEOUT_MS = 2000
_ADVISOR_CAS_ATTEMPTS = 4
_PHASE_RESERVED = "reserved"
_PHASE_EFFECTS = "effects"
_PHASE_COMPLETED = "completed"
_PHASE_RELEASED = "released"
_RESPONSE_NOT_RETAINED = "sahool.advisor.response_not_retained"
_REDIS_OK = (b"OK", "OK")


class AdvisorRequestConflict(Exception):
    """The same authenticated caller already used this key for another payload."""


class AdvisorRequestUnconfirmed(Exception):
    """The reservation exists without a response that can be replayed."""


class AdvisorResponseNotRetained(Exception):
    """The request completed, but its response was not retained for replay."""


class AdvisorReservationLost(RuntimeError):
    """The caller holds no confirmed reservation and may not start an owner-side write."""


class AdvisorReplayCapacityFull(RuntimeError):
    """The bounded admission shard has no free space for a new request."""


class _LedgerWriteNotOnDisk(RuntimeError):
    """Redis ran the write but did not report it on disk in time."""


class RedisAdvisorRequestStore:
    """Bound the replay ledger without reopening a request that may have written to an owner.

    Reservations before effects have leases. An effects or completion marker has no expiry,
    even after its cached response expires. New records occupy a slot in a watched admission
    shard. The shards bound newly admitted records to 8,192 and retained payloads to 32 MiB,
    excluding bounded metadata and records written by older versions. A saturated shard
    refuses new keys. Expired leases and response bytes are reclaimed only after Redis
    confirms the corresponding key is absent.

    A transaction checks the reservation generation and writes on one pinned connection.
    WAITAOF on that connection, outside MULTI, confirms the commit before it can dispatch
    owner writes or serve a replay. The existing WATCH/MULTI/EXEC ACL is sufficient.

    Every transaction holds exactly one write. This Redis runs with its default user
    disabled, and a server in that state can refuse a wrapped MULTI/EXEC while it loads its
    append-only file, losing the writes inside it at the next restart. A transaction with
    one write is not wrapped in the file. So a claim, its admission slot, a response and
    its marker are separate transactions, ordered so that a stop between two of them
    never lets a request run again:

    - a claim writes the lease first and takes its admission slot second, so no slot ever
      stands for a record that was not written. Only the slot write waits for the disk.
      The append-only file is one ordered log, so that wait covers the lease before it,
      and a claim returns only when both are on disk. A stop in between leaves a lease
      that expires;
    - a completion accounts the response bytes, stores the response while the holder's
      generation is still watched, and writes the marker last. Only the marker waits for
      the disk. A stop between the response and the marker leaves the stored response,
      which answers a retry of the same request.
    """

    def __init__(self, client: Any) -> None:
        self._client = client

    @staticmethod
    def binding(
        tenant_id: str, user_id: str, external_key: str, mode: str, body: dict[str, Any]
    ) -> tuple[str, str]:
        scope = json.dumps([tenant_id, user_id, external_key]).encode()
        payload = json.dumps([mode, body], sort_keys=True, separators=(",", ":"), allow_nan=False)
        key = _ADVISOR_REQUEST_KEY + hashlib.sha256(scope).hexdigest()
        return key, hashlib.sha256(payload.encode()).hexdigest()

    @staticmethod
    def _command(connection: Any, *args: Any) -> Any:
        connection.send_command(*args, check_health=False)
        return connection.read_response()

    @contextmanager
    def _watch(self, *keys: str) -> Iterator[Any]:
        pool = self._client.connection_pool
        connection = pool.get_connection()
        try:
            self._command(connection, "WATCH", *keys)
            yield connection
            self._command(connection, "UNWATCH")
        except BaseException:
            # A broken exchange can leave the connection inside MULTI. Disconnect rather
            # than returning a connection with an unknown transaction state to the pool.
            connection.disconnect()
            raise
        finally:
            pool.release(connection)

    def _commit(self, connection: Any, command: tuple[Any, ...], *, confirm: bool = True) -> bool:
        """Run one write under the connection's WATCH; ``False`` means a watched key changed.

        It takes a single write on purpose (see the class docstring). ``confirm=False`` is
        for a write that a later confirmed write on the same log covers.
        """
        self._command(connection, "MULTI")
        self._command(connection, *command)
        replies = self._command(connection, "EXEC")
        if replies is None:
            return False
        if len(replies) != 1 or replies[0] not in _REDIS_OK:
            raise RuntimeError("advisor request ledger transaction was not confirmed")
        if confirm:
            local, _ = self._command(connection, "WAITAOF", 1, 0, _ADVISOR_AOF_TIMEOUT_MS)
            if local != 1:
                raise _LedgerWriteNotOnDisk(
                    "advisor request ledger write was not confirmed on disk"
                )
        return True

    @staticmethod
    def _record(
        digest: str,
        phase: str,
        token: str,
        *,
        response_not_retained: bool = False,
        effects_transition: str | None = None,
    ) -> str:
        record: dict[str, Any] = {"digest": digest, "phase": phase, "token": token}
        if response_not_retained:
            record["response_not_retained"] = True
        if effects_transition is not None:
            record["effects_transition"] = effects_transition
        return json.dumps(record, sort_keys=True)

    def _read_record(self, connection: Any, key: str) -> dict[str, Any] | None:
        value = self._command(connection, "GET", key)
        if value is None:
            return None
        text = value.decode("ascii") if isinstance(value, bytes) else value
        try:
            record = json.loads(text)
        except ValueError:
            record = None
        if not isinstance(record, dict):
            # A bare digest comes from a version that did not distinguish reservation phases.
            return {"digest": text, "phase": _PHASE_EFFECTS, "token": ""}
        return record

    @staticmethod
    def _held(record: dict[str, Any] | None, digest: str, token: str, *phases: str) -> bool:
        return bool(
            token
            and record is not None
            and record.get("digest") == digest
            and record.get("token") == token
            and record.get("phase") in phases
        )

    @staticmethod
    def _admission_key(key: str) -> str:
        start = len(_ADVISOR_REQUEST_KEY)
        shard = int(key[start : start + 2], 16) % _ADVISOR_SHARDS
        return f"{_ADVISOR_REQUEST_KEY}admission:{shard:02x}"

    def _read_admissions(self, connection: Any, admission_key: str) -> dict[str, int]:
        raw = self._command(connection, "GET", admission_key)
        if raw is None:
            return {}
        entries = json.loads(raw)
        if (
            not isinstance(entries, dict)
            or len(entries) > _ADVISOR_SHARD_ENTRIES
            or any(
                not key.startswith(_ADVISOR_REQUEST_KEY)
                or len(key) != len(_ADVISOR_REQUEST_KEY) + 64
                or self._admission_key(key) != admission_key
                or type(size) is not int
                or not 0 <= size <= _ADVISOR_RESPONSE_MAX_BYTES
                for key, size in entries.items()
            )
            or sum(entries.values()) > _ADVISOR_SHARD_RESPONSE_BYTES
        ):
            raise RuntimeError("invalid advisor request admission ledger")
        return entries

    def _reserve_slot(self, connection: Any, admission_key: str, key: str) -> dict[str, int]:
        entries = self._read_admissions(connection, admission_key)
        if key not in entries and len(entries) >= _ADVISOR_SHARD_ENTRIES:
            # Every new claim writes the watched admission key. An absent request cannot gain
            # effects without a new claim, so an expired pre-effect lease may be reclaimed.
            entries = {
                member: size
                for member, size in entries.items()
                if self._command(connection, "GET", member) is not None
                or (size and self._command(connection, "GET", f"{member}:response") is not None)
            }
            if len(entries) >= _ADVISOR_SHARD_ENTRIES:
                raise AdvisorReplayCapacityFull("advisor request ledger shard capacity exhausted")
        entries[key] = 0
        return entries

    def _take_slot(self, admission_key: str, key: str) -> None:
        """Count a lease that is already written in its admission shard, and wait for the disk.

        The wait covers the lease as well: it was appended to the same log first. Without
        it a host failure could keep a confirmed lease and lose its slot, and the request
        would then run and fail at completion for want of a slot.
        """
        for _ in range(_ADVISOR_CAS_ATTEMPTS):
            with self._watch(admission_key) as connection:
                entries = self._reserve_slot(connection, admission_key, key)
                if self._commit(connection, ("SET", admission_key, json.dumps(entries))):
                    return
        raise AdvisorRequestUnconfirmed

    def claim(self, key: str, digest: str) -> tuple[dict[str, Any] | None, str | None]:
        """Return ``(None, token)`` for a new lease, or ``(response, None)`` to replay."""
        response_key = f"{key}:response"
        admission_key = self._admission_key(key)
        for _ in range(_ADVISOR_CAS_ATTEMPTS):
            token = ""
            with self._watch(key, response_key) as connection:
                record = self._read_record(connection, key)
                if record is None or record.get("phase") == _PHASE_RELEASED:
                    if self._command(connection, "GET", response_key) is not None:
                        # An orphan response cannot be bound to this payload.
                        raise AdvisorRequestUnconfirmed
                    # Refuse a full shard before writing anything. The slot itself is taken
                    # below, after the lease exists, and its write confirms this one.
                    self._reserve_slot(connection, admission_key, key)
                    token = secrets.token_hex(16)
                    reserved = self._record(digest, _PHASE_RESERVED, token)
                    if not self._commit(
                        connection,
                        (
                            "SET",
                            key,
                            reserved,
                            "NX" if record is None else "XX",
                            "EX",
                            _ADVISOR_RESERVATION_LEASE_S,
                        ),
                        confirm=False,
                    ):
                        continue
                else:
                    if record.get("digest") != digest:
                        raise AdvisorRequestConflict
                    if record.get("response_not_retained") is True:
                        raise AdvisorResponseNotRetained
                    if record.get("phase") == _PHASE_COMPLETED and record.get("token"):
                        # An older completion stored the generation with a TTL and might have
                        # treated an uncertain owner outcome as settled. Preserve the observed
                        # claim indefinitely, in a transaction of its own, and read it again.
                        marker = self._record(digest, _PHASE_EFFECTS, "")
                        self._commit(connection, ("SET", key, marker, "XX"))
                        continue
                    raw = self._command(connection, "GET", response_key)
                    if raw is None:
                        if record.get("phase") == _PHASE_COMPLETED and record.get("token") == "":
                            raise AdvisorResponseNotRetained
                        raise AdvisorRequestUnconfirmed
                    response = json.loads(raw)
                    if not isinstance(response, dict):
                        raise RuntimeError("invalid advisor request response")
                    # Bind the response to the watched record, and confirm the same response
                    # through AOF without extending its original expiry.
                    if not self._commit(connection, ("SET", response_key, raw, "XX", "KEEPTTL")):
                        continue
                    if response.get("receipt") == _RESPONSE_NOT_RETAINED:
                        raise AdvisorResponseNotRetained
                    return response, None
            try:
                self._take_slot(admission_key, key)
            except _LedgerWriteNotOnDisk:
                # Both writes ran and neither is known to be on disk. The lease stays and
                # refuses the key until it expires.
                raise
            except BaseException:
                # The lease is written but not counted. Nothing has run under it, so free
                # the key rather than hold it for the whole lease.
                with suppress(Exception):
                    self.release(key, digest, token)
                raise
            return None, token
        raise AdvisorRequestUnconfirmed

    def _restore_lease(self, key: str, digest: str, token: str, transition: str) -> None:
        with self._watch(key) as connection:
            record = self._read_record(connection, key)
            if (
                record is not None
                and record.get("effects_transition") == transition
                and self._held(record, digest, token, _PHASE_EFFECTS)
            ):
                reserved = self._record(digest, _PHASE_RESERVED, token)
                self._commit(
                    connection, ("SET", key, reserved, "XX", "EX", _ADVISOR_RESERVATION_LEASE_S)
                )

    def begin_effects(self, key: str, digest: str, token: str) -> None:
        """Durably remove the lease expiry before an owner-side write can start."""
        transition = secrets.token_hex(16)
        opened_here = False
        try:
            with self._watch(key) as connection:
                record = self._read_record(connection, key)
                if record is not None and self._held(
                    record, digest, token, _PHASE_RESERVED, _PHASE_EFFECTS
                ):
                    opened_here = record["phase"] == _PHASE_RESERVED
                    marker = self._record(
                        digest, _PHASE_EFFECTS, token, effects_transition=transition
                    )
                    if self._commit(connection, ("SET", key, marker, "XX")):
                        return
        except Exception as exc:
            if opened_here:
                # The caller never dispatched an effect. Only undo this exact promotion:
                # a second begin, even with the same token, replaces the transition marker.
                with suppress(Exception):
                    self._restore_lease(key, digest, token, transition)
            raise AdvisorReservationLost(
                "advisor request effects transition was not confirmed on disk"
            ) from exc
        raise AdvisorReservationLost("advisor request reservation is no longer held")

    def release(self, key: str, digest: str, token: str) -> bool:
        """Release only the current lease, before any owner-side write could occur."""
        with self._watch(key) as connection:
            record = self._read_record(connection, key)
            if not self._held(record, digest, token, _PHASE_RESERVED):
                return False
            released = self._record(digest, _PHASE_RELEASED, "")
            return self._commit(connection, ("SET", key, released, "XX", "PX", 1))

    def _reserve_response(
        self, connection: Any, entries: dict[str, int], key: str, size: int
    ) -> bool:
        if size > _ADVISOR_RESPONSE_MAX_BYTES:
            return False
        if sum(entries.values()) + size > _ADVISOR_SHARD_RESPONSE_BYTES:
            # The shard is watched so a concurrent cache write cannot race with accounting.
            for member, cached_bytes in entries.items():
                if cached_bytes and self._command(connection, "GET", f"{member}:response") is None:
                    entries[member] = 0
            if sum(entries.values()) + size > _ADVISOR_SHARD_RESPONSE_BYTES:
                return False
        entries[key] = size
        return True

    def complete(
        self,
        key: str,
        digest: str,
        token: str,
        response: dict[str, Any],
        *,
        settlement_confirmed: bool = True,
    ) -> None:
        payload = json.dumps(response, ensure_ascii=False, allow_nan=False).encode()
        response_key = f"{key}:response"
        admission_key = self._admission_key(key)
        held = (_PHASE_RESERVED, _PHASE_EFFECTS)
        with self._watch(key, response_key) as connection:
            record = self._read_record(connection, key)
            if not self._held(record, digest, token, *held):
                raise AdvisorReservationLost("advisor request reservation changed")
            if self._command(connection, "GET", response_key) is not None:
                raise RuntimeError("advisor request response already exists")

        retained = self._account_response(admission_key, key, len(payload))
        if retained:
            # The generation is still in the record, so a stale holder's write is refused
            # here. The marker below confirms this write: the file is one ordered log.
            self._write_held(
                key,
                digest,
                token,
                ("SET", response_key, payload, "NX", "EX", _ADVISOR_RESPONSE_TTL_S),
                watch=(key, response_key),
                confirm=False,
            )
        phase = _PHASE_COMPLETED if settlement_confirmed else _PHASE_EFFECTS
        marker = self._record(digest, phase, "", response_not_retained=not retained)
        self._write_held(key, digest, token, ("SET", key, marker, "XX"), watch=(key,))

    def _account_response(self, admission_key: str, key: str, size: int) -> bool:
        """Reserve the response's bytes in its shard; ``False`` means it is not retained."""
        for _ in range(_ADVISOR_CAS_ATTEMPTS):
            with self._watch(admission_key) as connection:
                entries = self._read_admissions(connection, admission_key)
                if key not in entries:
                    raise RuntimeError("advisor request admission is missing")
                if not self._reserve_response(connection, entries, key, size):
                    return False
                if self._commit(
                    connection, ("SET", admission_key, json.dumps(entries)), confirm=False
                ):
                    return True
        raise RuntimeError("advisor request completion contended")

    def _write_held(
        self,
        key: str,
        digest: str,
        token: str,
        command: tuple[Any, ...],
        *,
        watch: tuple[str, ...],
        confirm: bool = True,
    ) -> None:
        """Run one completion write while this holder's generation is still in the record."""
        for _ in range(_ADVISOR_CAS_ATTEMPTS):
            with self._watch(*watch) as connection:
                record = self._read_record(connection, key)
                if not self._held(record, digest, token, _PHASE_RESERVED, _PHASE_EFFECTS):
                    raise AdvisorReservationLost("advisor request reservation changed")
                if self._commit(connection, command, confirm=confirm):
                    return
        raise RuntimeError("advisor request completion contended")

    def aof_available(self) -> bool:
        """Probe local AOF support without writing a key or reserving a request."""
        try:
            local, _ = self._client.execute_command("WAITAOF", 1, 0, _ADVISOR_AOF_TIMEOUT_MS)
        except Exception:  # noqa: BLE001 — no upstream diagnostics leave the readiness boundary
            return False
        return type(local) is int and local == 1


def build_advisor_request_store() -> RedisAdvisorRequestStore | None:
    client = _redis_client_or_none(socket_timeout=3.0)
    return RedisAdvisorRequestStore(client) if client is not None else None
