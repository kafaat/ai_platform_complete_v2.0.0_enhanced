"""A browser handoff never consumes the next decision, including after a race."""

import asyncio

import pytest

from tests_v9 import test_farm_scope_decisions_live_pg as scope
from tests_v9.platform_test_login import create_platform_test_login

pytestmark = [pytest.mark.integration, pytest.mark.security]


def test_handoff_is_scoped_locked_and_never_sends_an_equipment_command(monkeypatch):
    async def case(w):
        ids = await scope._dispatches(w)
        base = "/api/v1/decision/dispatch"
        before = await w.written()
        page = await w.ok("owner", "GET", base + "/queue")
        assert page["selective_handoff"] and page["count"] == 4
        take = base + "/consume"
        params = dict(decision_id=ids["b"], field_id=w.field["b"], limit=1, channel="mobile_task")
        assert (await w.ask("a", "POST", take, **params)).status_code == 409
        for patch, code in [
            ({"limit": 2}, 422),
            ({"field_id": w.field["a"]}, 409),
            ({"decision_id": "stale"}, 409),
            ({"channel": "sms"}, 422),
        ]:
            result = await w.ask("owner", "POST", take, **(params | patch))
            assert result.status_code == code, result.text
        assert await w.written() == before
        contenders = await asyncio.gather(
            *(w.ask("owner", "POST", take, **params) for _ in range(2))
        )
        assert sorted(r.status_code for r in contenders) == [200, 409]
        won = next(r.json() for r in contenders if r.status_code == 200)
        assert won["consumed"] == 1 and won["channel"] == "mobile_task"
        (notice,) = won["notifications"]
        assert notice["decision_id"] == ids["b"] and notice["requires_human_action"] is True
        assert (await w.ask("owner", "POST", take, **params)).status_code == 409
        after = await w.ok("owner", "GET", base + "/queue")
        assert {r["decision_id"] for r in after["queued"]} == set(ids.values()) - {ids["b"]}
        assert (await w.written())["execution_ledger"] == before["execution_ledger"]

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
