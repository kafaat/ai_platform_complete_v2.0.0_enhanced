"""PATCH /api/v1/tasks/{id} honours Idempotency-Key.

The mobile offline outbox replays a task update after a lost reply. Without the key
check every replay ran the UPDATE again and emitted another TASK_UPDATED event.
"""

from contextlib import asynccontextmanager
from datetime import UTC, datetime

from api.main import get_current_user
from api.routers import tasks as mod
from core.canonical_schemas import UserRole, UserSchema
from fastapi import FastAPI
from fastapi.testclient import TestClient

_REPLAY_ID = "0b0c9f6e-1d2a-4e3b-8c4d-5e6f7a8b9c0d"


def _user(role=UserRole.MANAGER, *, farm_scope_loaded=False):
    return UserSchema(
        user_id="u1",
        tenant_id="00000000-0000-0000-0000-000000000001",
        role=role,
        name_ar="مدير",
        farm_scope_loaded=farm_scope_loaded,
    )


def _harness(
    monkeypatch,
    *,
    row_exists=True,
    current_status=None,
    queries=None,
    current_user=_user,
    visible_for_replay=None,
):
    updates = []
    events = []
    commands = {}

    class FakeConn:
        async def fetchval(self, query, task_id):
            assert task_id == "t-1"
            assert query.startswith("SELECT 1 FROM field_tasks WHERE task_id")
            if visible_for_replay is not None:
                return visible_for_replay(query)
            return 1 if row_exists else None

    @asynccontextmanager
    async def fake_tenant_connection(user):
        yield FakeConn()

    async def emit(conn, user, event_type, *args, **kwargs):
        # The platform no longer emits task events (DATA-01 PR-2): one would show up here.
        events.append(f"platform:{event_type}")

    class FakeCommandStore:
        def __init__(self, pool, conn=None):
            pass

        async def insert(self, cmd):
            if cmd.command_id in commands:
                return False
            commands[cmd.command_id] = cmd
            return True

        async def get(self, command_id):
            return commands.get(command_id)

        async def mark_succeeded(self, command_id, result):
            from api.command_store import CommandStatus

            commands[command_id].status = CommandStatus.SUCCEEDED
            commands[command_id].result = result

    # DATA-01 PR-2: the owner writes the change and records TASK_UPDATED; this fake applies the
    # same shared transition rule and records what the platform sent it.
    from api.routers import tasks as field_task_owner

    from shared.field_task_rules import task_transition_allowed

    async def owner_update(tenant_id, task_id, body):
        assert task_id == "t-1"
        if not row_exists:
            raise field_task_owner.TaskOwnerRefused(404, "task not found for this tenant")
        target = body.get("status")
        if (
            current_status is not None
            and target
            and not task_transition_allowed(current_status, target)
        ):
            raise field_task_owner.TaskOwnerRefused(
                409, {"code": "illegal_task_transition", "from": current_status, "to": target}
            )
        updates.append(body)
        if queries is not None:
            queries.append(body)
        events.append("TASK_UPDATED")
        return {
            "written": True,
            "task": {
                "task_id": "t-1",
                "field_id": "field-a",
                "task_type": "irrigation",
                "priority": 2,
                "status": target,
                "recommended_date": None,
                "estimated_duration_min": None,
                "estimated_cost_usd": None,
                "actual_cost_usd": "12.5",
                "assigned_to": None,
                "notes": None,
                "photo_url": None,
                "completed_at": "2026-10-26T00:00:00+00:00",
                "created_at": "2026-10-01T00:00:00+00:00",
            },
        }

    monkeypatch.setattr(field_task_owner, "owner_update_task", owner_update)
    monkeypatch.setattr(mod, "tenant_connection", fake_tenant_connection)
    monkeypatch.setattr(mod, "_emit_domain_event", emit, raising=False)
    # raising=False: على كودٍ لا يستورد الاسمين يُقاس السلوك (تنفيذٌ مكرَّر) لا خطأ التجهيز.
    monkeypatch.setattr(mod, "CommandStore", FakeCommandStore, raising=False)
    monkeypatch.setattr(mod, "get_pool", lambda: None, raising=False)
    app = FastAPI()
    app.include_router(mod.router)
    app.dependency_overrides[get_current_user] = current_user
    return TestClient(app), updates, events


def test_replayed_update_with_the_same_key_runs_once(monkeypatch):
    c, updates, events = _harness(monkeypatch)
    body = {"status": "completed"}
    first = c.patch("/api/v1/tasks/t-1", json=body, headers={"Idempotency-Key": _REPLAY_ID})
    again = c.patch("/api/v1/tasks/t-1", json=body, headers={"Idempotency-Key": _REPLAY_ID})
    assert first.status_code == 200 and again.status_code == 200
    assert again.json() == first.json()
    assert len(updates) == 1
    assert events == ["TASK_UPDATED"]


def test_replay_requires_current_authorization_to_update_the_task(monkeypatch):
    visible = True

    def worker():
        return _user(UserRole.WORKER, farm_scope_loaded=True)

    def check_scope(query):
        assert "public.sc_field_writable(field_id::text)" in query
        return 1 if visible else None

    client, updates, events = _harness(
        monkeypatch, current_user=worker, visible_for_replay=check_scope
    )
    body = {"status": "completed"}
    headers = {"Idempotency-Key": _REPLAY_ID}
    assert client.patch("/api/v1/tasks/t-1", json=body, headers=headers).status_code == 200
    visible = False
    assert client.patch("/api/v1/tasks/t-1", json=body, headers=headers).status_code == 404
    assert len(updates) == 1 and events == ["TASK_UPDATED"]


def test_replay_applies_the_current_analytics_permission_to_task_cost(monkeypatch):
    role = UserRole.MANAGER

    def current_user():
        return _user(role)

    client, updates, events = _harness(monkeypatch, current_user=current_user)
    body = {"status": "completed", "actual_cost_usd": 12.5}
    headers = {"Idempotency-Key": _REPLAY_ID}
    first = client.patch("/api/v1/tasks/t-1", json=body, headers=headers)
    assert first.status_code == 200 and first.json()["actual_cost_usd"] == 12.5
    role = UserRole.WORKER
    replay = client.patch("/api/v1/tasks/t-1", json=body, headers=headers)
    assert replay.status_code == 200
    assert replay.json() == first.json() | {"actual_cost_usd": None}
    assert len(updates) == 1 and events == ["TASK_UPDATED"]


def test_same_key_with_a_different_update_is_rejected(monkeypatch):
    c, updates, events = _harness(monkeypatch)
    c.patch(
        "/api/v1/tasks/t-1", json={"status": "completed"}, headers={"Idempotency-Key": _REPLAY_ID}
    )
    resp = c.patch(
        "/api/v1/tasks/t-1", json={"status": "in_progress"}, headers={"Idempotency-Key": _REPLAY_ID}
    )
    assert resp.status_code == 409
    assert len(updates) == 1


def test_without_a_key_each_update_runs(monkeypatch):
    c, updates, events = _harness(monkeypatch)
    c.patch("/api/v1/tasks/t-1", json={"status": "completed"})
    c.patch("/api/v1/tasks/t-1", json={"status": "completed"})
    assert len(updates) == 2
    assert events == ["TASK_UPDATED", "TASK_UPDATED"]


def test_missing_task_is_404_and_records_no_command(monkeypatch):
    c, updates, events = _harness(monkeypatch, row_exists=False)
    resp = c.patch(
        "/api/v1/tasks/t-1", json={"status": "completed"}, headers={"Idempotency-Key": _REPLAY_ID}
    )
    assert resp.status_code == 404
    assert events == []


def test_illegal_transition_is_409_and_emits_nothing(monkeypatch):
    c, updates, events = _harness(monkeypatch, current_status="completed")
    resp = c.patch("/api/v1/tasks/t-1", json={"status": "cancelled"})
    assert resp.status_code == 409
    assert resp.json()["detail"] == {
        "error": "illegal_task_transition",
        "from": "completed",
        "to": "cancelled",
    }
    assert events == []


def test_cancelled_task_cannot_be_completed(monkeypatch):
    c, _, events = _harness(monkeypatch, current_status="cancelled")
    assert c.patch("/api/v1/tasks/t-1", json={"status": "completed"}).status_code == 409
    assert events == []


def test_client_completed_at_and_cost_are_sent_to_the_owner(monkeypatch):
    """The owner stores the client's completion time (its SQL is measured live in
    services/field-management-service/test_fm_task_authority_live_pg.py)."""
    sent = []
    c, _, events = _harness(monkeypatch, current_status="in_progress", queries=sent)
    resp = c.patch(
        "/api/v1/tasks/t-1",
        json={
            "status": "completed",
            "completed_at": "2026-10-20T06:30:00Z",
            "actual_cost_usd": 12.5,
        },
    )
    assert resp.status_code == 200 and events == ["TASK_UPDATED"]
    assert sent[-1]["completed_at"].startswith("2026-10-20T06:30:00")
    assert float(sent[-1]["actual_cost_usd"]) == 12.5 and sent[-1]["status"] == "completed"


def test_a_repeat_completion_and_a_reopen_send_only_the_status(monkeypatch):
    sent = []
    c, _, _ = _harness(monkeypatch, current_status="completed", queries=sent)
    assert c.patch("/api/v1/tasks/t-1", json={"status": "completed"}).status_code == 200
    # The owner keeps the first stamp; the acting user is passed for its triggers.
    assert sent[-1] == {"status": "completed", "acting_user_id": "u1"}
    assert c.patch("/api/v1/tasks/t-1", json={"status": "pending"}).status_code == 200
    assert sent[-1] == {"status": "pending", "acting_user_id": "u1"}  # completed_at cleared


def test_future_completed_at_is_rejected_before_any_update(monkeypatch):
    c, updates, _ = _harness(monkeypatch, current_status="pending")
    resp = c.patch(
        "/api/v1/tasks/t-1", json={"status": "completed", "completed_at": "2999-01-01T00:00:00Z"}
    )
    assert resp.status_code == 422 and updates == []


def test_idempotency_digest_of_a_legacy_body_is_unchanged(monkeypatch):
    """New optional fields are excluded from the digest when absent, so an outbox replay of a
    request recorded before this change still matches its stored command."""
    import hashlib
    import json

    seen = {}

    class Store:
        def __init__(self, pool, conn=None):
            pass

    async def fake_idempotent(store, key, work, **kw):
        seen["digest"] = kw["request_digest"]
        return await work()

    c, _, _ = _harness(monkeypatch, current_status="pending")
    monkeypatch.setattr(mod, "_idempotent", fake_idempotent)
    monkeypatch.setattr(mod, "CommandStore", Store)
    c.patch(
        "/api/v1/tasks/t-1", json={"status": "in_progress"}, headers={"Idempotency-Key": _REPLAY_ID}
    )
    legacy = {"task_id": "t-1", "status": "in_progress", "photo_url": None, "notes": None}
    expected = hashlib.sha256(
        json.dumps(legacy, sort_keys=True, ensure_ascii=False).encode("utf-8")
    ).hexdigest()
    assert seen["digest"] == expected
