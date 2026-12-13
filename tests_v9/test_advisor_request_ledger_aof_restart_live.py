"""The advisor's request ledger after a Redis restart, on a real redis-server.

``sahool-redis-state`` runs with its ``default`` user disabled. A Redis in that state can
refuse a wrapped ``MULTI``/``EXEC`` while it loads its append-only file (the server logs
``NOPERM ACLs rules changed between the moment the transaction was accumulated and the EXEC
call``), and the writes inside it are gone after the restart. Measured on redis-server
7.0.15 and 7.4.11: a transaction with one write survives, because it is not wrapped in the
file; a transaction with two writes is lost.

So the ledger never puts two writes in one transaction, and this test restarts the server
started from the compose command line itself and reads every phase back:

- a reserved record keeps its lease;
- an effects record still has no expiry;
- a settled request is still ``completed``, with its response and its expiry, and replays;
- an unsettled request still has no expiry, and its response beside it still replays.

The server needs ``WAITAOF`` (Redis 7.2 or later): the compose rule grants it, and an older
server refuses that rule and does not start.
"""

from __future__ import annotations

import pytest

from tests_v9.test_redis_acl_per_service import (
    _live_binary,
    _login,
    _password_for,
    _running_server,
)

pytestmark = pytest.mark.integration

_SERVER = "sahool-redis-state"
_USER = "sahool-ai-agronomist"
_DIGEST = "d" * 64
_SETTLED = {"answer_ar": "نعم", "sources": [1, 2]}
_UNSETTLED = {"answer_ar": "ربما", "audit_event": {"status": "unconfirmed"}}


def test_every_ledger_phase_survives_an_aof_restart_with_the_default_user_disabled(tmp_path):
    from services.ai_agronomist.agent_stores import (
        AdvisorRequestUnconfirmed,
        RedisAdvisorRequestStore,
    )

    binary = _live_binary()
    password = _password_for("REDIS_AI_AGRONOMIST_PASSWORD")
    keys: dict[str, str] = {}

    def stored(admin) -> dict[str, tuple[str | None, int]]:
        names = {**keys, "unsettled response": f"{keys['unsettled']}:response"}
        return {name: (admin.get(key), admin.pexpiretime(key)) for name, key in names.items()}

    with _running_server(binary, _SERVER, tmp_path) as (port, admin):
        with _login(port, _USER, password) as advisor:
            store = RedisAdvisorRequestStore(advisor)
            for name in ("reserved", "effects", "settled", "unsettled"):
                keys[name], _ = store.binding("aof-tenant", "aof-user", name, "chat", {"q": name})
                cached, token = store.claim(keys[name], _DIGEST)
                assert cached is None and token
                if name != "reserved":
                    store.begin_effects(keys[name], _DIGEST, token)
                if name == "settled":
                    store.complete(keys[name], _DIGEST, token, _SETTLED, settled=True)
                if name == "unsettled":
                    store.complete(keys[name], _DIGEST, token, _UNSETTLED, settled=False)
                    store.note_unsettled()
        before = stored(admin)
        # The fixture measures what it claims: each phase is present before the restart.
        assert all(value is not None for value, _ in before.values()), before
        assert before["reserved"][1] > 0 and before["settled"][1] > 0
        assert before["effects"][1] == before["unsettled"][1] == -1
        assert before["unsettled response"][1] > 0

    with _running_server(binary, _SERVER, tmp_path) as (port, admin):
        assert stored(admin) == before
        with _login(port, _USER, password) as advisor:
            store = RedisAdvisorRequestStore(advisor)
            assert store.claim(keys["settled"], _DIGEST) == (_SETTLED, None)
            assert store.claim(keys["unsettled"], _DIGEST) == (_UNSETTLED, None)
            for name in ("reserved", "effects"):
                with pytest.raises(AdvisorRequestUnconfirmed):
                    store.claim(keys[name], _DIGEST)
        log = (tmp_path / "redis.log").read_text(encoding="utf-8", errors="replace")
        assert "NOPERM" not in log, log[-2000:]
