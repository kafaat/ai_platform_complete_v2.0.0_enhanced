"""A tenant connection that is handed back to the pool around slow external calls (PERF-09).

``tenant_connection`` keeps one pooled connection and one open transaction for the whole
``async with`` block. A path that awaits HTTP inside that block holds both for as long as the
upstream takes, so a slow provider drains the pool. ``TenantConnectionLease`` keeps the same
calling code (``conn.fetchrow(...)``) and adds ``released()``: the transaction is committed and
the connection returned for the duration of the external call, then a new tenant-scoped
transaction is opened. Tenant GUCs are set again by ``tenant_connection`` on every reopen, so
row-level security applies to every segment.

Each segment is its own transaction: rows read before a release can change before the next
segment. A caller that decides or writes after a release must re-read what it relies on.
"""

from __future__ import annotations

from collections.abc import Callable
from contextlib import AbstractAsyncContextManager, asynccontextmanager
from typing import Any


class TenantConnectionLease:
    def __init__(self, open_scope: Callable[[], AbstractAsyncContextManager[Any]]):
        self._open_scope = open_scope
        self._scope: AbstractAsyncContextManager[Any] | None = None
        self._conn: Any = None
        self.releases = 0

    async def __aenter__(self) -> TenantConnectionLease:
        await self._acquire()
        return self

    async def __aexit__(self, exc_type, exc, tb) -> bool | None:
        scope, self._scope, self._conn = self._scope, None, None
        if scope is None:  # reopening after a release failed; nothing is held
            return None
        return await scope.__aexit__(exc_type, exc, tb)

    async def _acquire(self) -> None:
        scope = self._open_scope()
        self._conn = await scope.__aenter__()
        self._scope = scope

    @asynccontextmanager
    async def released(self):
        """Commit and return the connection while the block runs; reopen afterwards.

        A new transaction is opened even when the block raises, so a handler that catches the
        error can keep using the connection exactly as it could with a plain one.
        """
        scope, self._scope, self._conn = self._scope, None, None
        if scope is None:
            raise RuntimeError("tenant connection lease is not held")
        await scope.__aexit__(None, None, None)
        self.releases += 1
        try:
            yield
        finally:
            await self._acquire()

    def __getattr__(self, name: str) -> Any:
        conn = self.__dict__.get("_conn")
        if conn is None:
            raise RuntimeError(f"tenant connection is released; cannot use .{name} during I/O")
        return getattr(conn, name)


@asynccontextmanager
async def released(conn: Any):
    """Release ``conn`` around external I/O when it is a lease; otherwise do nothing.

    Callers that pass a plain connection keep their single transaction, unchanged.
    """
    if isinstance(conn, TenantConnectionLease):
        async with conn.released():
            yield
    else:
        yield
