"""Retired browser handoffs cannot consume any historical decision, including after a race."""

import asyncio

import pytest

from tests_v9 import test_farm_scope_decisions_live_pg as scope
from tests_v9.platform_test_login import create_platform_test_login

pytestmark = [pytest.mark.integration, pytest.mark.security]


def test_retired_handoff_is_read_only_even_for_concurrent_selected_requests(monkeypatch):
    async def case(w):
        ids = await scope._dispatches(w)
        base = "/api/v1/decision/dispatch"
        before = await w.written()
        page = await w.ok("owner", "GET", base + "/queue")
        assert page["legacy_writes_retired"] and page["selective_handoff"] is False
        assert {r["decision_id"] for r in page["queued"]} == set(ids.values())
        scoped = await w.ok("a", "GET", base + "/queue")
        assert {r["decision_id"] for r in scoped["queued"]} == {ids["a"], ids["none"]}
        take = base + "/consume"
        params = dict(decision_id=ids["b"], field_id=w.field["b"], limit=1, channel="mobile_task")

        async def refused(actor, **changes):
            result = await w.ask(actor, "POST", take, **(params | changes))
            assert scope._code(result) == (410, "legacy_consumer_retired"), result.text
            assert "notifications" not in result.json() and ids["b"] not in result.text

        # Missing and out-of-scope selections cannot be distinguished.
        await refused("a")
        await refused("a", decision_id="stale")
        await refused("owner", field_id=w.field["a"])
        await refused("owner", limit=2)
        await refused("owner", channel="sms")
        assert await w.written() == before
        await asyncio.gather(refused("owner"), refused("owner"))
        assert await w.ok("owner", "GET", base + "/queue") == page
        assert await w.written() == before

    if not scope.DSN:
        pytest.skip("needs a migrated TEST_DATABASE_URL")
    if scope.ADMIN_DSN and scope.ADMIN_DSN != scope.DSN:
        scope._run(monkeypatch, "on", case)
        return

    # General CI supplies only the fixture owner's URL. Keep the concurrent HTTP
    # requests under RLS on their own restricted login, as in certification.
    app_dsn, cleanup = asyncio.run(create_platform_test_login(scope.DSN))
    try:
        monkeypatch.setattr(scope, "ADMIN_DSN", scope.DSN)
        monkeypatch.setattr(scope, "DSN", app_dsn)
        scope._run(monkeypatch, "on", case)
    finally:
        asyncio.run(cleanup())
