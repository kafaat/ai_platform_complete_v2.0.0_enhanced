"""The optional recommendation-policy read must not leave the request transaction aborted.

``_load_recommendation_policy`` is best-effort: any error returns ``None``. Swallowing a
failed SQL statement without rolling back to a savepoint leaves PostgreSQL's transaction
aborted, so the next statement on the same connection fails. This unit test injects the
failure into a model connection; it is not a live PostgreSQL certification.
"""

from __future__ import annotations

import asyncio
import os
import sys
from contextlib import asynccontextmanager

import pytest

pytestmark = pytest.mark.unit

_CORE = os.path.join(os.path.dirname(__file__), "..", "services", "sahool-platform")


def _load_module():
    if _CORE not in sys.path:
        sys.path.insert(0, _CORE)
    import api.field_context as fc
    import api.main  # noqa: F401 — resolve the application's router import cycle

    return fc


class _AbortingConn:
    """A failed statement aborts the transaction until a savepoint is rolled back."""

    def __init__(self, policy_error: Exception | None = None, value=None):
        self.aborted = False
        self.rollbacks = 0
        self.policy_error = policy_error
        self.value = value

    @asynccontextmanager
    async def transaction(self):
        was_aborted = self.aborted
        try:
            yield self
            assert not self.aborted, "aborted transaction cannot be released"
        except Exception:
            self.aborted = was_aborted
            self.rollbacks += 1
            raise

    async def fetchrow(self, sql, *args):
        assert not self.aborted, "current transaction is aborted"
        if "recommendation_engines" in sql and self.policy_error is not None:
            self.aborted = True
            raise self.policy_error
        if "recommendation_engines" in sql:
            return None if self.value is None else {"value": self.value}
        return {"ok": 1}


def test_failed_policy_read_leaves_the_connection_usable():
    fc = _load_module()
    conn = _AbortingConn(policy_error=RuntimeError('relation "settings" does not exist'))

    async def scenario():
        policy = await fc._load_recommendation_policy(conn)
        follow_up = await conn.fetchrow("SELECT 1 AS ok")
        return policy, follow_up

    policy, follow_up = asyncio.run(scenario())
    assert policy is None
    assert follow_up == {"ok": 1}
    assert conn.rollbacks == 1
    assert conn.aborted is False


def test_absent_policy_still_returns_none_without_a_rollback():
    fc = _load_module()
    conn = _AbortingConn()
    assert asyncio.run(fc._load_recommendation_policy(conn)) is None
    assert conn.rollbacks == 0
