"""The optional recommendation-policy read must not leave the request transaction aborted.

``_load_recommendation_policy`` is best-effort: any error returns ``None``. Swallowing a
failed SQL statement without rolling back to a savepoint leaves PostgreSQL's transaction
aborted, so the next statement on the same connection fails. Measured on a real
PostgreSQL connection: inside the transaction, ``search_path`` is narrowed to ``pg_temp``
so the ``settings`` lookup genuinely fails, then a follow-up statement must still run.
"""

from __future__ import annotations

import asyncio
import os
import sys

import pytest

pytestmark = pytest.mark.integration

_CORE = os.path.join(os.path.dirname(__file__), "..", "services", "sahool-platform")
_DSN = os.environ.get("TEST_DATABASE_URL")


def _load_module():
    if _CORE not in sys.path:
        sys.path.insert(0, _CORE)
    import api.field_context as fc
    import api.main  # noqa: F401 — resolve the application's router import cycle

    return fc


async def _scenario(fc, *, hide_settings: bool):
    import asyncpg

    conn = await asyncpg.connect(_DSN)
    try:
        async with conn.transaction():
            if hide_settings:
                await conn.execute("SET LOCAL search_path TO pg_temp")
            policy = await fc._load_recommendation_policy(conn)
            follow_up = await conn.fetchval("SELECT 1")
        return policy, follow_up
    finally:
        await conn.close()


@pytest.mark.skipif(not _DSN, reason="TEST_DATABASE_URL is not set")
def test_failed_policy_read_leaves_the_transaction_usable():
    fc = _load_module()
    policy, follow_up = asyncio.run(_scenario(fc, hide_settings=True))
    assert policy is None
    assert follow_up == 1


@pytest.mark.skipif(not _DSN, reason="TEST_DATABASE_URL is not set")
def test_readable_settings_still_answer_inside_the_savepoint():
    fc = _load_module()
    policy, follow_up = asyncio.run(_scenario(fc, hide_settings=False))
    assert follow_up == 1
    assert policy is None or isinstance(policy, set)
