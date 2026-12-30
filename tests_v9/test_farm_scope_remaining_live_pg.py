"""F180-N06 (ADR-0053): the readers that were left open when decisions got their farm scope (live PG).

Same world as ``test_farm_scope_decisions_live_pg`` (one tenant, farms A and B, real platform app
on a NOSUPERUSER NOBYPASSRLS role, real decision-service). With ``SAHOOL_FARM_SCOPE_ENFORCE`` on:

* the failed events and their requeue are the owner's alone, by name: an event cannot always be
  tied to a farm, so none is shown or requeued on a guess;
* the remote-sensing workspace, a service with no database, asks the platform for the field first
  and answers nothing when the platform cannot tell;
* a command is known to who sent it and to those who may see the field it names;
* a stored recommendation, the outcome recorded for it and the counts drawn from outcomes are those
  of the caller's farms;
* irrigation valves and schedules, the counts of them, and the commissioning records and certificates
  (ADR-0060) follow their field's farm. A valve is never registered on another tenant's field,
  whatever the switch says.

``FARM_SCOPE_DECISIONS_CERTIFICATION_REQUIRED=1`` turns a missing dependency or database into a
failure; without it every case is a declared skip that says why.
"""

from __future__ import annotations

import asyncio
import contextlib
import importlib.util
import json
import socket
import uuid
from pathlib import Path

import pytest

from tests_v9 import test_farm_scope_decisions_live_pg as farm_harness
from tests_v9.platform_test_login import create_platform_test_login
from tests_v9.test_farm_scope_decisions_live_pg import (  # noqa: F401
    ADMIN_DSN,
    DSN,
    NO_FARM,
    World,
    _code,
    _platform,
    _run,
    decision_service,
    decisions,
    httpx,
)
from tests_v9.test_irrigation_measured_evidence_journey_live_pg import TOKEN

pytestmark = [
    pytest.mark.integration,
    pytest.mark.security,
    pytest.mark.skipif(
        not (DSN and ADMIN_DSN),
        reason="declared skip (not a pass): needs TEST_DATABASE_URL and TEST_DATABASE_ADMIN_URL",
    ),
]

BFF = Path(__file__).resolve().parents[1] / "services" / "remote-sensing-workspace-bff" / "main.py"
FLAGS = pytest.mark.parametrize("flag", ["on", None], ids=["flag-on", "flag-off"])


# ── failed events ────────────────────────────────────────────────────────────────────────────
EVENTS = "/api/v1/admin/events/dead-letter"
OUTBOX = "/api/v1/admin/outbox/dead-letter"
OWNERS_ONLY = (403, "dead_letter_owner_only")


async def _failed(w: World) -> dict[str, int]:
    """A failed event of a field on each farm, and one that names no field anywhere."""
    out = {}
    for key, kind, entity, payload in (
        ("a", "field", w.field["a"], "{}"),
        ("b", "field", w.field["b"], "{}"),
        ("nowhere", "equipment", f"eq-{w.tag}", '{"status": "broken"}'),
    ):
        event = await w.admin.fetchval(
            "INSERT INTO events (event_type, entity_type, entity_id, tenant_id, payload, source)"
            " VALUES ('test.failed', $1, $2, $3::uuid, $4::jsonb, 'system') RETURNING event_id",
            kind,
            entity,
            w.tenant,
            payload,
        )
        out[key] = await w.admin.fetchval(
            "INSERT INTO event_outbox (event_id, nats_subject, status, retry_count, last_error)"
            " VALUES ($1, 'sahool.test', 'failed', 9, $2) RETURNING outbox_id",
            event,
            f"refused by {entity}",
        )
    return out


async def _states(w: World, failed: dict[str, int]) -> dict[str, str]:
    rows = await w.admin.fetch(
        "SELECT outbox_id, status FROM event_outbox WHERE outbox_id = ANY($1::bigint[])",
        list(failed.values()),
    )
    status = {r["outbox_id"]: r["status"] for r in rows}
    return {key: status[outbox] for key, outbox in failed.items()}


def _requeues(failed: dict[str, int], key: str) -> list[tuple[str, dict]]:
    return [
        (f"{EVENTS}/{failed[key]}/requeue", {}),
        (f"{EVENTS}/requeue-all", {}),
        (f"{OUTBOX}/requeue", {"outbox_id": failed[key]}),
        (f"{OUTBOX}/requeue", {}),
    ]


def test_failed_events_are_the_owners_to_see_and_to_requeue(monkeypatch):
    async def case(w):
        failed = await _failed(w)
        still = dict.fromkeys(failed, "failed")
        for who in ("a", "nobody"):
            for path in (EVENTS, OUTBOX):
                refusal = await w.ask(who, "GET", path)
                assert _code(refusal) == OWNERS_ONLY
                assert w.tag not in refusal.text
            # His own farm's event too: the next one may name no field, and then nothing tells.
            for key in failed:
                for path, query in _requeues(failed, key):
                    await w.refused(who, OWNERS_ONLY, "POST", path, **query)
            # One that does not exist is told the same.
            await w.refused(who, OWNERS_ONLY, "POST", f"{EVENTS}/0/requeue")
        assert await _states(w, failed) == still
        for path in (EVENTS, OUTBOX):
            assert (await w.ok("owner", "GET", path))["total"] == 3
        await w.ok("owner", "POST", f"{EVENTS}/{failed['a']}/requeue")
        await w.ok("owner", "POST", f"{OUTBOX}/requeue", outbox_id=failed["b"])
        assert await _states(w, failed) == {"a": "pending", "b": "pending", "nowhere": "failed"}
        assert await w.ok("owner", "POST", f"{EVENTS}/requeue-all") == {"requeued_count": 1}

    _run(monkeypatch, "on", case)


def test_with_the_flag_off_any_manager_sees_and_requeues_failed_events(monkeypatch):
    async def case(w):
        failed = await _failed(w)
        for path in (EVENTS, OUTBOX):
            assert (await w.ok("nobody", "GET", path))["total"] == 3
        for number, (path, query) in enumerate(_requeues(failed, "b")):
            await w.ok("nobody", "POST", path, **query)
            assert (await _states(w, failed))["b"] == "pending", number
            await w.admin.execute(
                "UPDATE event_outbox SET status = 'failed', retry_count = 9"
                " WHERE outbox_id = ANY($1::bigint[])",
                list(failed.values()),
            )
        assert _code(await w.ask("nobody", "POST", f"{EVENTS}/0/requeue"))[0] == 404

    _run(monkeypatch, None, case)


# ── a command by its id ──────────────────────────────────────────────────────────────────────
@FLAGS
def test_a_command_is_known_to_its_sender_and_on_a_granted_farm(monkeypatch, flag):
    async def case(w):
        ids = {}
        payloads = {key: {"field_id": field} for key, field in w.field.items()}
        payloads |= {
            "gone": {"field_id": f"fd-gone-{w.tag}"},
            "nowhere": {},
            "nested": {"plan": {"field_id": w.field["a"]}},  # not looked for there
        }
        for sender, keys in (("owner", payloads), ("a", ("b", "nowhere"))):
            for key in keys:
                ids[sender, key] = await w.admin.fetchval(
                    "INSERT INTO commands (command_id, command_type, actor_id, tenant_id, payload,"
                    " source) VALUES (gen_random_uuid(), 'test', $1, $2::uuid, $3::jsonb, 'web')"
                    " RETURNING command_id",
                    w.sub[sender],
                    w.tenant,
                    json.dumps(payloads[key]),
                )
        known = {
            "owner": set(ids),
            "a": {("owner", "a"), ("owner", "none"), ("a", "b"), ("a", "nowhere")},
            "nobody": {("owner", "none")},
        }
        for who, seen in known.items():
            for name, command in ids.items():
                answer = await w.ask(who, "GET", f"/api/v1/commands/{command}")
                if name in seen or not flag:
                    assert answer.json() == {"command_id": str(command), "found": True}, (who, name)
                else:
                    assert _code(answer) == (404, "الأمر غير موجود"), (who, name)
            for unknown in (uuid.uuid4(), "not-an-id"):
                answer = await w.ask(who, "GET", f"/api/v1/commands/{unknown}")
                assert _code(answer) == (404, "الأمر غير موجود")

    _run(monkeypatch, flag, case)


# ── the remote-sensing workspace ─────────────────────────────────────────────────────────────
@contextlib.asynccontextmanager
async def _workspace(w: World):
    """The real service, asking the real platform over HTTP and the real decision-service."""
    import uvicorn

    spec = importlib.util.spec_from_file_location("farm_scope_workspace_bff", BFF)
    bff = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(bff)
    listener = socket.socket()
    listener.bind(("127.0.0.1", 0))
    app = w.platform._transport.app
    server = uvicorn.Server(uvicorn.Config(app, lifespan="off", log_level="error"))
    serving = asyncio.create_task(server.serve(sockets=[listener]))
    while not server.started:
        await asyncio.sleep(0.01)
    w.mp.setattr(bff, "PLATFORM_URL", f"http://127.0.0.1:{listener.getsockname()[1]}")
    w.mp.setattr(bff, "DECISION_URL", w.decision_url)
    w.mp.setenv("DECISION_SERVICE_TOKEN", TOKEN)
    for upstream in ("INDICATORS_URL", "VEGETATION_URL"):
        w.mp.setattr(bff, upstream, "http://127.0.0.1:1")

    async with httpx.AsyncClient(
        transport=httpx.ASGITransport(app=bff.app, raise_app_exceptions=False),
        base_url="http://workspace",
    ) as client:

        async def ask(who, field):
            return await client.get(
                f"/v1/fields/{field}/remote-sensing-workspace",
                params={"season_id": "s1", "include": "decisions,outcomes"},
                headers={**w.headers[who], "X-Tenant-Id": w.tenant},
            )

        try:
            yield ask
        finally:
            server.should_exit = True
            await serving


def _seen(response) -> list[str]:
    assert response.status_code == 200, response.text[:300]
    return [d["decision_id"] for d in response.json()["sections"]["decisions"]["decisions"]]


@FLAGS
def test_the_workspace_shows_a_field_only_to_those_who_may_see_it(monkeypatch, decisions, flag):
    async def case(w):
        stored = {key: (await w.candidate(key))["decision_id"] for key in w.field}
        gone = f"fd-gone-{w.tag}"
        for who in ("owner", "a"):  # what the platform tells the service about its caller
            me = (await w.ok(who, "GET", "/api/v1/auth/me"))["user"]
            assert me.get("farm_scope_enforced") is (True if flag and who == "a" else None)
        async with _workspace(w) as ask:
            for key, field in w.field.items():
                assert _seen(await ask("owner", field)) == [stored[key]]
            assert _seen(await ask("owner", gone)) == []
            assert _seen(await ask("a", w.field["a"])) == [stored["a"]]
            assert _seen(await ask("a", w.field["none"])) == [stored["none"]]
            for who, field in (("a", w.field["b"]), ("nobody", w.field["a"]), ("a", gone)):
                answer = await ask(who, field)
                if flag:  # another farm's field and one that does not exist: the same words
                    assert (answer.status_code, answer.json()) == (
                        404,
                        {"detail": "workspace_field_not_found"},
                    )
                else:
                    assert answer.status_code == 200
            if not flag:
                assert _seen(await ask("a", w.field["b"])) == [stored["b"]]
            await w.grant("a", "a", active=False)
            assert (await ask("a", w.field["a"])).status_code == (404 if flag else 200)

    _run(monkeypatch, flag, case, decisions)


def test_the_workspace_is_closed_while_the_platform_cannot_tell(monkeypatch, decisions):
    async def case(w):
        from api.routers import fields

        await w.candidate("a")
        async with _workspace(w) as ask:
            assert (await ask("a", w.field["a"])).status_code == 200
            w.mp.setattr(fields, "_FIELD_DETAIL_SELECT", "no_such_column")  # its own 503
            answer = await ask("a", w.field["a"])
            assert (answer.status_code, answer.json()) == (
                503,
                {"detail": "workspace_field_scope_unavailable"},
            )

    _run(monkeypatch, "on", case, decisions)


# ── recommendations and their outcomes ───────────────────────────────────────────────────────
RECS = "/api/v1/recommendations"
NO_REC = (404, "recommendation not found")
NO_FIELD = (404, "field_not_found")
# The harvest and the outcome of a recommendation ask the server's grant whatever the switch says.
NOT_HIS_REC = (403, "recommendation_farm_unavailable")


async def _recommended(w: World) -> dict[str, str]:
    """A stored recommendation on every field, on a field that is gone, and one that names none."""
    out = {}
    for key in (*w.field, "gone", "nowhere"):
        out[key] = f"rec-{key}-{w.tag}"
        await w.admin.execute(
            "INSERT INTO recommendations (rec_id, tenant_id, farm_id, field_id, crop, delivered,"
            " recommendation, issued_at) VALUES ($1, $2::uuid, $3, $4, 'wheat', true,"
            """ '{"predicted_yield_t_ha": 4.0}'::jsonb, now() - interval '400 days')""",
            out[key],
            w.tenant,
            w.farm.get(key),
            {**w.field, "gone": f"fd-gone-{w.tag}"}.get(key),
        )
    return out


def _outcome(field: str, rec: str | None = None, **more) -> dict:
    body = {"crop": "wheat", "field_id": field, "actual_yield_t_ha": 3.0, "accepted": True}
    return {**body, **({"recommendation_id": rec} if rec else {}), **more}


async def _outcomes(w: World) -> list:
    """Every stored recommendation outcome of the tenant, in both stores (one database here holds
    the platform's, the other decision-service's)."""
    rows = await w.admin.fetch(
        "SELECT * FROM recommendation_outcomes WHERE tenant_id = $1::uuid ORDER BY outcome_id",
        w.tenant,
    )
    reconciled = await w.service("GET", "/v1/outcomes/reconciled")
    return [tuple(r) for r in rows] + [reconciled["outcome_reconciliation"]]


@FLAGS
def test_a_stored_recommendation_is_read_on_a_granted_farm_only(monkeypatch, flag):
    async def case(w):
        stored = await _recommended(w)
        for key, rec in stored.items():
            assert (await w.ok("owner", "GET", f"{RECS}/{rec}"))["rec_id"] == rec
            for who, seen in (("a", {"a", "none"}), ("nobody", {"none"})):
                answer = await w.ask(who, "GET", f"{RECS}/{rec}")
                if key == who or (key == "none" and not flag):
                    assert answer.status_code == 200, (who, key)
                elif key in seen or not flag:
                    assert _code(answer) == NOT_HIS_REC, (who, key)
                else:
                    assert _code(answer) == NO_REC, (who, key)
        assert _code(await w.ask("a", "GET", f"{RECS}/no-such")) == NO_REC

    _run(monkeypatch, flag, case)


@FLAGS
def test_advice_given_for_another_farm_stays_closed_after_the_field_moved(monkeypatch, flag):
    """The field is on farm A now. Its older recommendation was issued for farm B."""

    async def case(w):
        rec = (await _recommended(w))["a"]
        assert (await w.ask("a", "GET", f"{RECS}/{rec}")).status_code == 200
        older = f"rec-older-{w.tag}"
        await w.admin.execute(
            "INSERT INTO recommendations (rec_id, tenant_id, farm_id, field_id, crop, delivered,"
            " recommendation, issued_at) VALUES ($1, $2::uuid, $3, $4, 'wheat', true, '{}', now())",
            older,
            w.tenant,
            w.farm["b"],
            w.field["a"],
        )
        assert _code(await w.ask("a", "GET", f"{RECS}/{older}")) == NOT_HIS_REC
        assert (await w.ask("owner", "GET", f"{RECS}/{older}")).status_code == 200

    _run(monkeypatch, flag, case)


@pytest.mark.parametrize("strict", [False, True], ids=["platform-stores", "service-stores"])
def test_an_outcome_is_recorded_on_a_granted_farm_only(monkeypatch, decisions, strict):
    async def case(w):
        stored, field = await _recommended(w), w.field
        path = f"{RECS}/outcomes"
        done = _outcome(field["b"], stored["b"])
        assert (await w.ask("owner", "POST", path, done)).status_code == 201
        before = await _outcomes(w)
        for who, body, told in (
            ("a", _outcome(field["b"], stored["b"], actual_yield_t_ha=9.0), NO_FIELD),
            ("a", done, NO_FIELD),  # a repeat is not answered with the stored outcome
            ("nobody", _outcome(field["a"], stored["a"]), NO_FIELD),
            ("a", _outcome(field["b"]), NO_FIELD),
            ("a", _outcome(f"fd-gone-{w.tag}"), NO_FIELD),
            ("a", _outcome(field["none"], stored["none"]), NO_FARM),
            # His own field, but the recommendation of another: nothing of it is told or completed.
            ("a", _outcome(field["a"], stored["b"]), NO_REC),
            ("a", _outcome(field["a"], stored["b"], predicted_yield_t_ha=1.0), NO_REC),
            ("a", _outcome(field["a"], stored["nowhere"]), NO_REC),
            ("a", _outcome(field["a"], stored["gone"]), NO_REC),
        ):
            assert _code(await w.ask(who, "POST", path, body)) == told, (who, body)
        assert await _outcomes(w) == before
        for body in (_outcome(field["a"], stored["a"]), _outcome(field["a"], stored["a"])):
            assert (await w.ask("a", "POST", path, body)).status_code == 201
        assert await _outcomes(w) != before
        for key in ("none", "nowhere"):
            on = _outcome(field.get(key, field["a"]), stored[key])
            assert (await w.ask("owner", "POST", path, on)).status_code == 201

    _run(monkeypatch, "on", case, decisions, strict)


def test_an_outcome_recorded_for_an_unstored_recommendation_stays_with_its_field(
    monkeypatch, decisions
):
    """The recommendation's row is not there; the outcome's own field says whose it is."""

    async def case(w):
        path, rec = f"{RECS}/outcomes", f"advice-{w.tag}"
        pending = _outcome(w.field["b"], rec, actual_yield_t_ha=None)
        assert (await w.ask("owner", "POST", path, pending)).status_code == 201
        before = await _outcomes(w)
        answer = await w.ask("a", "POST", path, _outcome(w.field["a"], rec))
        assert _code(answer) == NO_REC
        assert await _outcomes(w) == before

    _run(monkeypatch, "on", case, decisions)


def test_a_reused_key_does_not_answer_after_the_grant_is_gone(monkeypatch, decisions):
    async def case(w):
        key = {"Idempotency-Key": str(uuid.uuid4())}
        for person in ("a", "nobody"):
            w.headers[person] |= key
        body = _outcome(w.field["a"])
        first = await w.ask("a", "POST", f"{RECS}/outcomes", body)
        assert first.status_code == 201
        await w.grant("a", "a", active=False)
        assert _code(await w.ask("a", "POST", f"{RECS}/outcomes", body)) == NO_FIELD
        # The field and the grant are on farm B now. The kept answer is of farm A's outcome.
        await w.admin.execute(
            "UPDATE fields SET farm_id = $1 WHERE field_id = $2", w.farm["b"], w.field["a"]
        )
        await w.grant("a", "b")
        assert _code(await w.ask("a", "POST", f"{RECS}/outcomes", body)) == NOT_HIS_REC

    _run(monkeypatch, "on", case, decisions)


@pytest.mark.parametrize("strict", [False, True], ids=["platform-stores", "service-stores"])
def test_with_the_flag_off_an_outcome_still_needs_the_grant(monkeypatch, decisions, strict):
    async def case(w):
        stored, before = await _recommended(w), await _outcomes(w)
        for who, key in (("nobody", "a"), ("nobody", "b"), ("a", "b")):
            body = _outcome(w.field[key], stored[key])
            assert _code(await w.ask(who, "POST", f"{RECS}/outcomes", body)) == NOT_HIS_REC
        nowhere = _outcome(f"fd-gone-{w.tag}")  # the owner reads such a record, and adds none
        assert _code(await w.ask("owner", "POST", f"{RECS}/outcomes", nowhere)) == NOT_HIS_REC
        assert await _outcomes(w) == before
        for who, key in (("a", "a"), ("nobody", "none")):
            body = _outcome(w.field[key], stored[key])
            assert (await w.ask(who, "POST", f"{RECS}/outcomes", body)).status_code == 201

    _run(monkeypatch, None, case, decisions, strict)


@FLAGS
def test_learning_counts_the_outcomes_of_the_callers_farms(monkeypatch, flag):
    async def case(w):
        fields = {**w.field, "gone": f"fd-gone-{w.tag}"}
        for number, (key, field) in enumerate(fields.items()):
            await w.admin.executemany(
                "INSERT INTO recommendation_outcomes (tenant_id, field_id, farm_id, crop,"
                " predicted_yield_t_ha, actual_yield_t_ha, accepted, matured_within_lag,"
                " outcome_recorded_at) VALUES ($1::uuid, $2, $3, 'wheat', 4, $4, true, true, now())",
                [(w.tenant, field, w.farm.get(key), 2 + number)] * 10**number,
            )
        seen = {
            "owner": 1111,
            "a": 101 if flag else 1111,  # farm A and the field that is on no farm
            "nobody": 100 if flag else 1111,
        }
        for who, count in seen.items():
            status = await w.ok(who, "GET", "/api/v1/learning/activation-status")
            assert status["schema_ready"]
            assert _numbers(status) >= {count}, (who, status)
            assert flag is None or who == "owner" or 1111 not in _numbers(status)
            for query in ({}, {"crop_id": "wheat"}):
                bias = await w.ok(who, "GET", "/api/v1/learning/prediction-calibration", **query)
                assert bias["has_pairs"] and count in _numbers(bias), (who, bias)

    _run(monkeypatch, flag, case)


def _numbers(value) -> set:
    if isinstance(value, dict):
        return set().union(set(), *map(_numbers, value.values()))
    if isinstance(value, list):
        return set().union(set(), *map(_numbers, value))
    return {value} if isinstance(value, int) and not isinstance(value, bool) else set()


# ── irrigation valves and schedules ──────────────────────────────────────────────────────────
VALVES = "/api/v1/irrigation/valves"
SCHEDULES = "/api/v1/irrigation/schedules"
NO_VALVE = (404, "الصمّام غير موجود")
NO_SCHEDULE = (404, "جدول الريّ غير موجود")
NO_SUCH_FIELD = (404, "الحقل غير موجود ضمن هذا المستأجِر")


async def _watered(w: World) -> tuple[dict[str, str], dict[str, str]]:
    """A closed valve and an enabled schedule on each field, and one of each on no field."""
    valves, schedules = {}, {}
    for key in ("a", "b", "none", "nowhere"):
        valves[key], schedules[key] = f"v-{key}-{w.tag}", f"sch-{key}-{w.tag}"
        await w.admin.execute(
            "INSERT INTO irrigation_valves (valve_id, tenant_id, name, field_id, status)"
            " VALUES ($1, $2::uuid, $1, $3, 'closed')",
            valves[key],
            w.tenant,
            w.field.get(key),
        )
        await w.admin.execute(
            "INSERT INTO irrigation_schedules (schedule_id, tenant_id, field_id, valve_id, name,"
            " start_time, duration_min) VALUES ($1, $2::uuid, $3, $4, $1, '05:00', 30)",
            schedules[key],
            w.tenant,
            w.field.get(key),
            valves[key],
        )
    return valves, schedules


async def _irrigation(w: World) -> tuple:
    """What a refused call must leave as it was: valves, schedules, runs and events."""
    return tuple(
        [
            await w.admin.fetchval(
                f"SELECT md5(coalesce(string_agg(t::text, '|' ORDER BY t::text), '')) FROM {table} t"
                " WHERE tenant_id::text = $1",
                w.tenant,
            )
            for table in ("irrigation_valves", "irrigation_schedules", "irrigation_runs", "events")
        ]
    )


# What a manager granted farm A is told: nothing of farm B exists; a field with no farm, or none at
# all, is the owner's to change.
@pytest.mark.parametrize(
    "key, answer",
    [("b", NO_VALVE), ("none", NO_FARM), ("nowhere", NO_VALVE)],
    ids=["other-farm", "field-on-no-farm", "no-field"],
)
def test_a_valve_is_switched_on_a_granted_farm_only(monkeypatch, key, answer):
    async def case(w):
        valves, _ = await _watered(w)
        await w.ok("a", "POST", f"{VALVES}/{valves['a']}/state", {"status": "open"})
        before = await _irrigation(w)
        for who, told in (("a", answer), ("nobody", answer)):
            asked = await w.ask(who, "POST", f"{VALVES}/{valves[key]}/state", {"status": "open"})
            assert _code(asked) == told
        assert await _irrigation(w) == before
        await w.ok("owner", "POST", f"{VALVES}/{valves[key]}/state", {"status": "open"})

    _run(monkeypatch, "on", case)


@pytest.mark.parametrize(
    "key, answer",
    [("b", NO_SCHEDULE), ("none", NO_FARM), ("nowhere", NO_SCHEDULE)],
    ids=["other-farm", "field-on-no-farm", "no-field"],
)
def test_a_schedule_is_deleted_on_a_granted_farm_only(monkeypatch, key, answer):
    async def case(w):
        _, schedules = await _watered(w)
        await w.ok("a", "DELETE", f"{SCHEDULES}/{schedules['a']}")
        before = await _irrigation(w)
        for who in ("a", "nobody"):
            asked = await w.ask(who, "DELETE", f"{SCHEDULES}/{schedules[key]}")
            assert _code(asked) == answer
        assert await _irrigation(w) == before
        await w.ok("owner", "DELETE", f"{SCHEDULES}/{schedules[key]}")

    _run(monkeypatch, "on", case)


@pytest.mark.parametrize("what", ["valve", "schedule"])
def test_nothing_is_added_to_a_field_the_caller_may_not_write(monkeypatch, what):
    """Not on another farm's field, not on one with no farm, and not on no field at all."""

    async def case(w):
        valves, _ = await _watered(w)
        path, body = {
            "valve": (VALVES, {"name": "new"}),
            "schedule": (SCHEDULES, {"name": "new", "start_time": "06:00", "duration_min": 5}),
        }[what]
        before = await _irrigation(w)
        for field, told in (
            (w.field["b"], NO_SUCH_FIELD),
            (w.field["none"], NO_FARM),
            (None, NO_FARM),
        ):
            assert _code(await w.ask("a", "POST", path, {**body, "field_id": field})) == told
        if what == "schedule":
            for valve, more in (("nowhere", {}), ("b", {}), ("b", {"field_id": w.field["a"]})):
                asked = {**body, "valve_id": valves[valve], **more}
                assert _code(await w.ask("a", "POST", path, asked)) == NO_VALVE, (valve, more)
        assert await _irrigation(w) == before
        for who, field in (("a", w.field["a"]), ("owner", w.field["b"]), ("owner", None)):
            answer = await w.ask(who, "POST", path, {**body, "field_id": field})
            assert answer.status_code == 201, answer.text[:300]

    _run(monkeypatch, "on", case)


def test_a_repeated_irrigation_request_is_asked_about_its_farm_again(monkeypatch):
    """The key a manager used while farm A was his does not answer after the grant is gone."""

    async def case(w):
        valves, _ = await _watered(w)
        sent = [
            (VALVES, {"name": "new", "field_id": w.field["a"]}, NO_SUCH_FIELD),
            (f"{VALVES}/{valves['a']}/state", {"status": "open"}, NO_VALVE),
            (
                SCHEDULES,
                {"name": "new", "start_time": "09:00", "duration_min": 5, "valve_id": valves["a"]},
                NO_VALVE,
            ),
        ]
        sent = [(path, body, told, str(uuid.uuid4())) for path, body, told in sent]
        first = [await _keyed(w, "a", path, body, key) for path, body, _told, key in sent]
        assert [answer.status_code for answer in first] == [201, 200, 201]
        before = await _irrigation(w)
        for (path, body, _told, key), answer in zip(sent, first, strict=True):
            assert (await _keyed(w, "a", path, body, key)).json() == answer.json()
        await w.grant("a", "a", active=False)
        for path, body, told, key in sent:
            assert _code(await _keyed(w, "a", path, body, key)) == told
        assert await _irrigation(w) == before

    _run(monkeypatch, "on", case)


@FLAGS
def test_no_valve_is_registered_on_another_tenants_field(monkeypatch, flag):
    async def case(w):
        async with World(w.mp, flag, w.decision_url, w.strict) as other:
            before = [await _irrigation(tenant) for tenant in (w, other)]
            for who in ("owner", "a", "nobody"):
                for field in (other.field["a"], other.field["none"], f"gone-{w.tag}"):
                    for key in (None, str(uuid.uuid4())):
                        body = {"name": "stolen", "field_id": field}
                        assert _code(await _keyed(w, who, VALVES, body, key)) == NO_SUCH_FIELD
            assert [await _irrigation(tenant) for tenant in (w, other)] == before

    _run(monkeypatch, flag, case)


@FLAGS
def test_no_valve_is_registered_with_another_tenants_device(monkeypatch, flag):
    """The owner table proves a device belongs to the tenant, before any valve or event write."""

    async def case(w):
        async with World(w.mp, flag, w.decision_url, w.strict) as other:
            own_device = f"act-{w.tag}"
            foreign_device = f"act-{other.tag}"
            for tenant, device in ((w, own_device), (other, foreign_device)):
                await tenant.admin.execute(
                    "INSERT INTO iot_devices (device_id, tenant_id, name, type, field_id)"
                    " VALUES ($1, $2::uuid, $1, 'actuator', $3)",
                    device,
                    tenant.tenant,
                    tenant.field["a"],
                )
            before = [await _irrigation(tenant) for tenant in (w, other)]
            for who in ("owner", "a"):
                for device in (foreign_device, f"missing-{w.tag}", own_device.upper()):
                    for key in (None, str(uuid.uuid4())):
                        body = {"name": "invalid", "field_id": w.field["a"], "device_id": device}
                        answer = await _keyed(w, who, VALVES, body, key)
                        assert _code(answer) == (404, "device_not_found")
            assert [await _irrigation(tenant) for tenant in (w, other)] == before

            for device in (own_device, None):
                body = {"name": "allowed", "field_id": w.field["a"], "device_id": device}
                key = str(uuid.uuid4())
                answer = await _keyed(w, "a", VALVES, body, key)
                assert answer.status_code == 201, answer.text
                valve_id = answer.json()["valve_id"]
                assert (
                    await w.admin.fetchval(
                        "SELECT device_id FROM irrigation_valves WHERE valve_id = $1", valve_id
                    )
                    == device
                )
                after = await _irrigation(w)
                replay = await _keyed(w, "a", VALVES, body, key)
                assert replay.status_code == 201
                assert replay.json() == answer.json()
                assert await _irrigation(w) == after

    _run(monkeypatch, flag, case)


@FLAGS
def test_two_tenants_registering_valves_at_once_keep_to_their_own_devices(monkeypatch, flag):
    """Requests of both tenants share the pool: each is judged by its own tenant's devices."""

    async def case(w):
        async with World(w.mp, flag, w.decision_url, w.strict) as other:
            device = {w: f"act-{w.tag}", other: f"act-{other.tag}"}
            for tenant, name in device.items():
                await tenant.admin.execute(
                    "INSERT INTO iot_devices (device_id, tenant_id, name, type, field_id)"
                    " VALUES ($1, $2::uuid, $1, 'actuator', $3)",
                    name,
                    tenant.tenant,
                    tenant.field["a"],
                )
            sent = [(at, of) for _ in range(6) for at in (w, other) for of in (w, other)]
            answers = await asyncio.gather(
                *(
                    _keyed(
                        at,
                        "a" if turn % 2 else "owner",
                        VALVES,
                        {"name": "v", "field_id": at.field["a"], "device_id": device[of]},
                        str(uuid.uuid4()),
                    )
                    for turn, (at, of) in enumerate(sent)
                )
            )
            for (at, of), answer in zip(sent, answers, strict=True):
                if at is of:
                    assert answer.status_code == 201, answer.text
                else:
                    assert _code(answer) == (404, "device_not_found")
            for tenant, name in device.items():
                stored = await tenant.admin.fetch(
                    "SELECT device_id FROM irrigation_valves"
                    " WHERE tenant_id = $1::uuid AND device_id IS NOT NULL",
                    tenant.tenant,
                )
                assert [row["device_id"] for row in stored] == [name] * 6

    _run(monkeypatch, flag, case)


async def _keyed(w: World, who: str, path: str, body: dict, key: str | None = None):
    headers = {**w.headers[who], **({"Idempotency-Key": key} if key else {})}
    return await w.platform.request("POST", path, json=body, headers=headers)


@pytest.mark.parametrize("path, name", [(VALVES, "valve_id"), (SCHEDULES, "schedule_id")])
def test_the_irrigation_lists_leave_out_the_other_farm(monkeypatch, path, name):
    async def case(w):
        ids = dict(zip((VALVES, SCHEDULES), await _watered(w), strict=True))[path]

        async def listed(who):
            return {row[name] for row in await w.ok(who, "GET", path)}

        assert await listed("owner") == set(ids.values())
        assert await listed("a") == {ids["a"], ids["none"]}
        assert await listed("nobody") == {ids["none"]}
        if path == SCHEDULES:
            for who, key, seen in (("owner", "b", 200), ("a", "a", 200), ("a", "b", 404)):
                answer = await w.ask(who, "GET", path, field_id=w.field[key])
                assert answer.status_code == seen
                assert seen == 404 or [row[name] for row in answer.json()] == [ids[key]]

    _run(monkeypatch, "on", case)


def test_the_operations_summary_counts_the_valves_and_schedules_that_are_seen(monkeypatch):
    async def case(w):
        w.mp.setenv("FEATURE_OPERATIONS_WALL", "1")
        await _watered(w)
        for who, count in (("owner", 4), ("a", 2), ("nobody", 1)):
            summary = await w.ok(who, "GET", "/api/v1/operations/summary")
            seen = summary["irrigation"]
            assert (seen["valves"], seen["schedules"]) == (count, count), who

    _run(monkeypatch, "on", case)


@FLAGS
def test_what_a_moved_valve_left_on_the_other_farm_is_not_named(monkeypatch, flag):
    """A valve that came from farm B left its schedule there, and one of farm A's schedules names a
    valve that has gone to B. The times still clash, so the 409 stays; the ids are not told."""

    async def case(w):
        valves, schedules = await _watered(w)
        async with w.admin.transaction():
            # Moved without the mark of a change: v321's rollback, tested elsewhere, refuses it.
            await w.admin.execute("SET LOCAL session_replication_role = replica")
            for valve, to in ((valves["b"], w.field["a"]), (valves["a"], w.field["b"])):
                await w.admin.execute(
                    "UPDATE irrigation_valves SET field_id = $2 WHERE valve_id = $1", valve, to
                )
        body = {"name": "n", "start_time": "05:10", "duration_min": 5, "valve_id": valves["b"]}
        for who, named in (("owner", True), ("a", not flag)):
            clash = await w.ask(who, "POST", SCHEDULES, body)
            assert clash.status_code == 409, clash.text
            assert "يتعارض جدول الريّ" in clash.json()["detail"]
            assert (schedules["b"] in clash.text) is named, who
            for query in ({}, {"field_id": w.field["a"]}):
                listed = await w.ok(who, "GET", SCHEDULES, **query)
                (own,) = [row for row in listed if row["schedule_id"] == schedules["a"]]
                assert own["valve_id"] == (valves["a"] if named else None), (who, query)
        # On a valve of the same farm the other schedule is named, as before.
        await w.admin.execute(
            "UPDATE irrigation_schedules SET field_id = $2 WHERE schedule_id = $1",
            schedules["b"],
            w.field["a"],
        )
        assert schedules["b"] in (await w.ask("a", "POST", SCHEDULES, body)).text

    _run(monkeypatch, flag, case)


def test_with_the_flag_off_valves_and_schedules_are_the_tenants(monkeypatch):
    async def case(w):
        valves, schedules = await _watered(w)
        assert len(await w.ok("nobody", "GET", VALVES)) == 4
        assert len(await w.ok("nobody", "GET", SCHEDULES)) == 4
        for key in valves:
            await w.ok("nobody", "POST", f"{VALVES}/{valves[key]}/state", {"status": "open"})
            await w.ok("nobody", "DELETE", f"{SCHEDULES}/{schedules[key]}")
        body = {"name": "n", "field_id": w.field["none"]}
        assert (await w.ask("nobody", "POST", VALVES, body)).status_code == 201

    _run(monkeypatch, None, case)


def test_a_schedule_without_a_field_is_on_its_valves_farm(monkeypatch):
    """As the mobile form stored them before a schedule took its valve's field."""

    async def case(w):
        _, schedules = await _watered(w)
        await w.admin.execute(
            "UPDATE irrigation_schedules SET field_id = NULL WHERE tenant_id = $1::uuid", w.tenant
        )
        seen = {row["schedule_id"] for row in await w.ok("a", "GET", SCHEDULES)}
        assert seen == {schedules["a"], schedules["none"]}
        for key, told in (("b", NO_SCHEDULE), ("none", NO_FARM)):
            assert _code(await w.ask("a", "DELETE", f"{SCHEDULES}/{schedules[key]}")) == told
        await w.ok("a", "DELETE", f"{SCHEDULES}/{schedules['a']}")

    _run(monkeypatch, "on", case)


# ── commissioning: a valve's flow test, a field's soak, a system's certificate (ADR-0060) ─────
ENGINEERING = "/api/v1/irrigation/engineering/commissioning"
NO_RECORD = (404, {"error": "commissioning_record_not_found"})
UNKNOWN_VALVE = (404, {"error": "valve_not_found"})
RECORDS = "irrigation_commissioning_tests_v2"
CERTIFICATES = "irrigation_commissioning_certificates_v2"


class Commissioning:
    """A valve with an actuator on each field, older than its tests, and specialists everywhere."""

    def __init__(self, w: World):
        self.w = w

    async def __aenter__(self):
        from api.platform_runtime import tenant_connection
        from api.routers.rbac import grant_specialty
        from core.canonical_schemas import UserRole, UserSchema

        w = self.w
        self.valve, _ = await _watered(w)
        async with w.admin.transaction():
            await w.admin.execute("SET LOCAL session_replication_role = replica")
            for key, valve in self.valve.items():
                await w.admin.execute(
                    "INSERT INTO iot_devices (device_id, tenant_id, name, type, field_id)"
                    " VALUES ($1, $2::uuid, $1, 'actuator', $3)",
                    f"act-{valve}",
                    w.tenant,
                    w.field.get(key),
                )
                await w.admin.execute(
                    "UPDATE irrigation_valves SET device_id = $2, binding_changed_at = NULL,"
                    " created_at = now() - interval '1 year' WHERE valve_id = $1",
                    valve,
                    f"act-{valve}",
                )
        owner = UserSchema(
            user_id=w.sub["owner"], tenant_id=w.tenant, role=UserRole.OWNER, name_ar="م"
        )
        async with tenant_connection(owner) as conn:
            for who in ("a", "a2", "nobody", "owner2"):
                await grant_specialty(
                    conn, owner, w.sub[who], "irrigation", reason="live test 2026"
                )
        return self

    async def __aexit__(self, *exc):
        """v321's rollback refuses a database that still holds these, and another file tests it."""
        async with self.w.admin.transaction():
            await self.w.admin.execute("SET LOCAL session_replication_role = replica")
            await self.w.admin.execute(
                f"DELETE FROM {RECORDS} WHERE tenant_id = $1::uuid", self.w.tenant
            )
            await self.w.admin.execute(
                "UPDATE irrigation_valves SET binding_changed_at = NULL WHERE tenant_id = $1::uuid",
                self.w.tenant,
            )

    async def send(self, who, record, key=None, **body):
        path = f"{ENGINEERING}/certificates"
        return await _keyed(self.w, who, path, {"record": record, **body}, key or str(uuid.uuid4()))

    async def ok(self, who, record, **body) -> dict:
        answer = await self.send(who, record, **body)
        assert answer.status_code == 200, (who, record, answer.text[:400])
        return answer.json()

    def flow(self, key) -> dict:
        from datetime import UTC, datetime, timedelta

        return {
            "valve_id": self.valve[key],
            "measured_volume_m3": 60.0,
            "duration_sec": 900,
            "instrument": "portable meter",
            "tested_at": (datetime.now(UTC) - timedelta(minutes=5)).isoformat(),
        }

    def soak(self, key) -> dict:
        return {"field_id": self.w.field[key], "soak_sec": 300, "reason": "clay, no runoff seen"}

    async def stored(self) -> tuple:
        return tuple(
            [
                await self.w.admin.fetchval(
                    "SELECT md5(coalesce(string_agg(t::text, '|' ORDER BY t::text), ''))"
                    f" FROM {table} t WHERE tenant_id = $1::uuid",
                    self.w.tenant,
                )
                for table in (RECORDS, CERTIFICATES)
            ]
        )


def _said(answer) -> tuple:
    """The status, and the whole detail unless it names a reason."""
    code = _code(answer)
    return code if code[1] is not None else (code[0], answer.json()["detail"])


def test_commissioning_records_are_written_on_a_granted_farm_only(monkeypatch):
    """Both managers hold the irrigation specialty; only the farm differs. Another farm's valve or
    record answers as one that does not exist, before anything about it is told."""

    async def case(w):
        async with Commissioning(w) as c:
            unknown = await c.send("a", "valve_flow_test", **{**c.flow("a"), "valve_id": "v-0"})
            assert (unknown.status_code, unknown.json()["detail"]) == UNKNOWN_VALVE
            before = await c.stored()
            for key, told in (("b", UNKNOWN_VALVE), ("nowhere", UNKNOWN_VALVE), ("none", NO_FARM)):
                assert _said(await c.send("a", "valve_flow_test", **c.flow(key))) == told, key
            # What a valve of the other farm lacks is not told either.
            await w.admin.execute(
                "UPDATE irrigation_valves SET device_id = NULL WHERE valve_id = $1", c.valve["b"]
            )
            assert _said(await c.send("a", "valve_flow_test", **c.flow("b"))) == UNKNOWN_VALVE
            for key, told in (("b", NO_FIELD), ("none", NO_FARM)):
                assert _said(await c.send("a", "field_soak", **c.soak(key))) == told, key
                design = {
                    "asset_id": str(uuid.uuid4()),
                    "field_id": w.field[key],
                    "quantities": {"flow_lps": 27},
                    "source_reference": "drawing 7",
                    "observed_at": "2026-12-01T00:00:00Z",
                }
                assert _said(await c.send("a", "asset_design", **design)) == told, key
            assert await c.stored() == before

            await w.admin.execute(
                "UPDATE irrigation_valves SET device_id = 'act-' || valve_id WHERE valve_id = $1",
                c.valve["none"],
            )
            soaks = {k: await c.ok("owner2", "field_soak", **c.soak(k)) for k in ("a", "b", "none")}
            tests = {k: await c.ok("owner", "valve_flow_test", **c.flow(k)) for k in ("a", "none")}
            before = await c.stored()
            why = "it was measured wrong"
            for who, key, told in (
                ("a", "b", NO_RECORD),
                ("a", "none", NO_FARM),
                ("nobody", "a", NO_RECORD),
            ):
                sent = [("withdrawal", {"record_id": soaks[key]["record_id"], "reason": why})]
                if key in tests:
                    seen = {k: tests[key][k] for k in ("record_id", "content_digest")}
                    sent.append(("valve_flow_approval", seen))
                    sent.append(("withdrawal", {"record_id": seen["record_id"], "reason": why}))
                for record, body in sent:
                    assert _said(await c.send(who, record, **body)) == told, (who, key, record)
            gone = await c.send("a", "withdrawal", record_id="ctr_0", reason=why)
            assert (gone.status_code, gone.json()["detail"]) == NO_RECORD
            assert await c.stored() == before

            seen = {k: tests["a"][k] for k in ("record_id", "content_digest")}
            assert (await c.ok("a", "valve_flow_approval", **seen))["state"] == "in_force"
            withdrawn = await c.ok("a", "withdrawal", record_id=soaks["a"]["record_id"], reason=why)
            assert withdrawn["state"] == "withdrawn"

    _run(monkeypatch, "on", case)


async def _until_it_waits(w: World, sent: asyncio.Task) -> None:
    """Until the request waits for the transaction that is open on ``w.admin``."""
    async with asyncio.timeout(10):
        while not await w.admin.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity a"
            " WHERE pg_backend_pid() = ANY (pg_blocking_pids(a.pid)))"
        ):
            assert not sent.done(), sent.result().text
            await asyncio.sleep(0.01)


def test_a_flow_test_is_recorded_while_its_field_is_being_deleted(monkeypatch):
    """Deleting a field takes the field's row, then the valve's (its foreign key clears it). A flow
    test that took the valve first and then asked for the field waited for the deletion, which
    waited for it: PostgreSQL ended one of them, and the recorder got a 500."""

    async def case(w):
        from api.field_context import delete_field_row

        async with Commissioning(w) as c:
            before = await c.stored()
            async with w.admin.transaction():
                # The deletion has the field's row, as its first step does, and not yet the valve's.
                await w.admin.execute(
                    "SELECT 1 FROM fields WHERE field_id = $1 FOR UPDATE", w.field["a"]
                )
                sent = asyncio.create_task(c.send("a", "valve_flow_test", **c.flow("a")))
                await _until_it_waits(w, sent)
                await delete_field_row(w.admin, w.field["a"], "حذف الحقل")
            answer = await sent
            assert answer.status_code == 404, (answer.status_code, answer.text[:200])
            assert _said(answer) == UNKNOWN_VALVE
            assert await c.stored() == before
            assert (
                await w.admin.fetchval(
                    "SELECT count(*) FROM irrigation_valves WHERE valve_id = $1 AND field_id IS NULL",
                    c.valve["a"],
                )
                == 1
            )

    _run(monkeypatch, "on", case)


def test_who_may_not_see_a_field_is_not_told_what_its_record_would_need(monkeypatch):
    """Without the specialty too: another farm's field answers as one that does not exist."""

    async def case(w):
        from api.platform_runtime import tenant_connection
        from api.routers.rbac import revoke_specialty
        from core.canonical_schemas import UserRole, UserSchema

        async with Commissioning(w) as c:
            owner = UserSchema(
                user_id=w.sub["owner"], tenant_id=w.tenant, role=UserRole.OWNER, name_ar="م"
            )
            async with tenant_connection(owner) as conn:
                await revoke_specialty(
                    conn, owner, w.sub["a"], "irrigation", reason="live test 2026"
                )
            before = await c.stored()
            assert _said(await c.send("a", "field_soak", **c.soak("b"))) == NO_FIELD
            own = await c.send("a", "field_soak", **c.soak("a"))
            assert own.status_code == 403 and "specialty" in own.text
            assert await c.stored() == before

    _run(monkeypatch, "on", case)


def test_a_repeated_commissioning_request_is_asked_about_its_farm_again(monkeypatch):
    async def case(w):
        async with Commissioning(w) as c:
            sent = [("valve_flow_test", c.flow("a")), ("field_soak", c.soak("a"))]
            sent = [(record, body, str(uuid.uuid4())) for record, body in sent]
            first = [await c.send("a", record, key, **body) for record, body, key in sent]
            assert [answer.status_code for answer in first] == [200, 200]
            for (record, body, key), answer in zip(sent, first, strict=True):
                assert (await c.send("a", record, key, **body)).json() == answer.json()
            await w.grant("a", "a", active=False)
            before = await c.stored()
            for record, body, key in sent:
                assert _said(await c.send("a", record, key, **body)) == NO_RECORD
            # The same when the field is taken off its farm: seen by all, written by the owner.
            await w.grant("a", "a")
            await w.admin.execute(
                "UPDATE fields SET farm_id = NULL WHERE field_id = $1", w.field["a"]
            )
            for record, body, key in sent:
                assert _said(await c.send("a", record, key, **body)) == NO_FARM
            assert await c.stored() == before

    _run(monkeypatch, "on", case)


def test_a_flow_test_is_refused_when_its_valve_moves_to_the_other_farm_meanwhile(monkeypatch):
    """The farm is asked before the valve's row is locked, and again of the row that was locked."""

    async def case(w):
        async with Commissioning(w) as c:
            before = await c.stored()
            async with w.admin.transaction():
                await w.admin.execute(
                    "UPDATE irrigation_valves SET field_id = $2 WHERE valve_id = $1",
                    c.valve["a"],
                    w.field["b"],
                )
                sent = asyncio.create_task(c.send("a", "valve_flow_test", **c.flow("a")))
                await _until_it_waits(w, sent)
            # Not "the valve was changed": that would tell where it is not.
            assert _said(await sent) == NO_SUCH_FIELD
            assert await c.stored() == before

    _run(monkeypatch, "on", case)


@FLAGS
def test_a_record_of_a_field_that_is_gone_takes_no_decision(monkeypatch, flag):
    """Nobody is asked about its farm here: the switch is off, or it is the owner."""

    async def case(w):
        async with Commissioning(w) as c:
            soak = await c.ok("owner2", "field_soak", **c.soak("a"))
            await w.admin.execute(
                "DELETE FROM irrigation_schedules WHERE field_id = $1", w.field["a"]
            )
            await w.admin.execute("DELETE FROM fields WHERE field_id = $1", w.field["a"])
            before = await c.stored()
            for who in ("owner2", "a"):
                told = await c.send(
                    who, "withdrawal", record_id=soak["record_id"], reason="the field is gone now"
                )
                expected = NO_RECORD if flag and who == "a" else NO_SUCH_FIELD
                assert _said(told) == expected, (who, told.text[:200])
            assert await c.stored() == before

    _run(monkeypatch, flag, case)


@FLAGS
def test_the_valve_list_shows_no_record_of_the_other_farm(monkeypatch, flag):
    """A valve that was moved here from farm B brings none of its records from there, and an older
    one from here does not take their place."""

    async def case(w):
        async with Commissioning(w) as c:
            approve = ("record_id", "content_digest")
            for key in ("a", "b"):
                await c.ok("owner2", "field_soak", **c.soak(key))
                test = await c.ok("owner", "valve_flow_test", **c.flow(key))
                await c.ok("owner2", "valve_flow_approval", **{k: test[k] for k in approve})
                await c.ok("owner", "valve_flow_test", **c.flow(key))

            async def told(who):
                parts = ("flow_test", "flow_test_waiting", "field_soak")
                return {
                    row["valve_id"]: {
                        part: row[part] and row[part]["field_id"] for part in parts if row[part]
                    }
                    for row in await w.ok(who, "GET", VALVES)
                }

            a, b = w.field["a"], w.field["b"]
            every = {
                c.valve[key]: dict.fromkeys(("flow_test", "flow_test_waiting", "field_soak"), at)
                for key, at in (("a", a), ("b", b))
            } | {c.valve["none"]: {}, c.valve["nowhere"]: {}}
            assert await told("owner") == every
            if flag is None:
                assert await told("nobody") == every
                return
            assert await told("a") == {c.valve["a"]: every[c.valve["a"]], c.valve["none"]: {}}
            assert await told("nobody") == {c.valve["none"]: {}}

            # Farm B's valve now stands on farm A, with a test from before it went to B.
            move = "UPDATE irrigation_valves SET field_id = $2 WHERE valve_id = $1"
            await w.admin.execute(move, c.valve["b"], a)
            await w.admin.execute(move, c.valve["a"], b)
            assert (await told("owner"))[c.valve["b"]] == {"flow_test": b, "field_soak": a}
            assert await told("a") == {c.valve["b"]: {"field_soak": a}, c.valve["none"]: {}}
            async with w.admin.transaction():
                await w.admin.execute("SET LOCAL session_replication_role = replica")
                await w.admin.execute(
                    f"UPDATE {RECORDS} SET tested_at = tested_at - interval '1 day', valve_id = $2"
                    " WHERE valve_id = $1",
                    c.valve["a"],
                    c.valve["b"],
                )
            assert await told("a") == {c.valve["b"]: {"field_soak": a}, c.valve["none"]: {}}

    _run(monkeypatch, flag, case)


def _certificate(w: World, field: str, system: str, version: int) -> dict:
    from datetime import UTC, datetime, timedelta

    from api.irrigation_commissioning_runtime import AUTOMATION_REQUIRED_TEST_TYPES

    now = datetime.now(UTC)
    return {
        "certificate_id": f"cert-{uuid.uuid4().hex}",
        "tenant_id": w.tenant,
        "field_id": field,
        "system_id": system,
        "specification_version": "1",
        "specification_digest": uuid.uuid4().hex * 2,
        "capability_graph_digest": uuid.uuid4().hex * 2,
        "commissioning_version": version,
        "tested_at": (now - timedelta(hours=1)).isoformat(),
        "valid_until": (now + timedelta(days=30)).isoformat(),
        "tests": [
            {
                "test_id": f"t-{kind}",
                "test_type": kind,
                "outcome": "pass",
                "tested_at": (now - timedelta(hours=1)).isoformat(),
                "evidence_digests": ["a" * 64],
            }
            for kind in sorted(AUTOMATION_REQUIRED_TEST_TYPES)
        ],
        "safety_interlocks": dict.fromkeys(
            ("emergency_stop", "dry_run_protection", "overpressure_protection"), True
        ),
        # Accounts are integers (users.id), as the auth service issues them.
        "issued_by": "17",
        "reviewed_by": "18",
    }


@FLAGS
def test_a_systems_certificate_follows_its_fields_farm(monkeypatch, flag):
    async def case(w):
        async with Commissioning(w) as c:

            async def issue(who, key, system, version, outcome="pass"):
                body = _certificate(w, w.field.get(key, f"gone-{w.tag}"), system, version)
                body["tests"][0]["outcome"] = outcome
                return await w.ask(who, "POST", f"{ENGINEERING}/certificates", body)

            async def current(who, system):
                return await w.ask(who, "GET", f"{ENGINEERING}/systems/{system}/current")

            for key in ("a", "b", "none"):
                answer = await issue("owner", key, f"sys-{key}", 1)
                assert answer.status_code == 200, answer.text[:400]
            certificate = (await current("owner", "sys-b")).json()
            asked = {
                "requested_mode": "supervised",
                "certificate": certificate,
                "decision_approved": True,
                "telemetry_fresh": True,
                "execution_window_valid": True,
                "adapter_capable": True,
            }
            before = await c.stored()
            if flag is None:
                for key in ("a", "b", "none"):
                    assert (await current("nobody", f"sys-{key}")).status_code == 200
                assert (await issue("nobody", "a", "sys-b", 2)).status_code == 200
                assert await c.stored() != before
                return

            none = (404, "NO_VALID_COMMISSIONING_CERTIFICATE")
            assert _said(await current("a", "sys-b")) == _said(await current("a", "sys-0")) == none
            assert _said(await current("nobody", "sys-a")) == none
            for who, key in (("a", "a"), ("a", "none"), ("nobody", "none"), ("owner", "b")):
                assert (await current(who, f"sys-{key}")).status_code == 200, (who, key)
            told = [
                (await w.ok(who, "POST", f"{ENGINEERING}/authorize", asked))
                for who in ("a", "owner")
            ]
            assert [answer["execution_allowed"] for answer in told] == [False, True], told

            taken = (409, "commissioning certificate conflict")
            for key, system, answer in (
                ("b", "sys-b", (404, "field_not_found")),
                ("gone", "sys-new", (404, "field_not_found")),
                ("none", "sys-none", NO_FARM),
                # The other farm's certificate would be retired by this one.
                ("a", "sys-b", taken),
                ("a", "sys-none", taken),
            ):
                assert _said(await issue("a", key, system, 2)) == answer, (key, system)
            assert await c.stored() == before
            assert (await issue("a", "a", "sys-a", 2)).status_code == 200
            assert (await issue("owner", "a", "sys-b", 2)).status_code == 200
            # Newest on farm A now; moved back to B it is not replaced by an older one of A.
            assert (await current("a", "sys-b")).status_code == 200
            assert (await issue("owner", "b", "sys-b", 3)).status_code == 200
            assert _said(await current("a", "sys-b")) == none
            # A newer one that failed on farm B does not retire the pass on farm A, and is not
            # shown; the pass does not take its place, for the manager as for the owner.
            assert (await issue("owner", "a", "sys-moved", 1)).status_code == 200
            assert (await current("a", "sys-moved")).status_code == 200
            assert (await issue("owner", "b", "sys-moved", 2, "fail")).status_code == 200
            for who in ("a", "owner"):
                assert _said(await current(who, "sys-moved")) == none, who

    _run(monkeypatch, flag, case)


# ── the records a field carries: alerts, devices, documents, harvest, boundaries, drawings ─────
SQUARE = (
    '{"type": "Polygon", "coordinates": '
    "[[[44.0, 15.0], [44.01, 15.0], [44.01, 15.01], [44.0, 15.01], [44.0, 15.0]]]}"
)
GIS = "/api/v1/gis/cloud-native"
SEEN = {"owner": {"a", "b", "none", "nowhere"}, "a": {"a", "none"}, "nobody": {"none"}}


def _seen_lots(who: str, flag) -> set[str]:
    """Harvest lots follow the server's grants with the switch off too. On, a lot of a field that
    is on no farm is the owner's."""
    return SEEN[who] - ({"none"} if flag and who != "owner" else set())


async def _put(w: World, table: str, **row) -> None:
    """One row of the tenant; a ``dict`` is written as JSON, ``geom`` as a geometry."""
    names = ["tenant_id", *row]
    casts = {"tenant_id": "$1::uuid", "geom": "ST_SetSRID(ST_GeomFromGeoJSON({}), 4326)"}
    places = [casts.get(name, "{}").format(f"${n}") for n, name in enumerate(names, 1)]
    values = [json.dumps(v) if isinstance(v, dict) else v for v in row.values()]
    await w.admin.execute(
        f"INSERT INTO {table} ({', '.join(names)}) VALUES ({', '.join(places)})", w.tenant, *values
    )


async def _recorded(w: World) -> dict[str, dict[str, str]]:
    """One of each record on every field and, where the table allows it, one that names no field.
    The ids say which: ``{"alert": {"a": "al-a-…"}}``."""
    from datetime import UTC, date, datetime, timedelta

    ids: dict[str, dict[str, str]] = {}
    today, now = date.today(), datetime.now(UTC)
    raster_ids = {key: str(uuid.uuid4()) for key in SEEN["owner"]}
    # The newest alert is on farm B: the last activity must not tell of it.
    at = {"a": 3, "none": 4, "b": 1, "nowhere": 2}
    for key in ("a", "b", "none", "nowhere"):
        on = {"field_id": w.field.get(key)}

        def name(kind, key=key):
            return ids.setdefault(kind, {}).setdefault(key, f"{kind}-{key}-{w.tag}")

        await _put(
            w,
            "alerts",
            alert_id=name("alert"),
            alert_type="other",
            severity="warning",
            created_at=now - timedelta(hours=at[key]),
            **on,
        )
        if on["field_id"]:
            await _put(
                w, "seasons", season_id=name("sea"), status="active", sowing_date=today, **on
            )
        await _put(w, "iot_devices", device_id=name("dev"), name="d", type="soil_moisture", **on)
        await _put(w, "device_telemetry", device_id=name("dev"), sensor_type=name("read"), value=21)
        await _put(w, "documents", doc_id=name("doc"), category="other", title="t", **on)
        await _put(
            w,
            "raster_registry",
            id=raster_ids[key],
            scene_id=name("scene"),
            product_date=today,
            index_type="ndvi",
            cog_url=f"s3://x/{name('scene')}.tif",
            **on,
        )
        await _put(
            w,
            "drawing_features",
            feature_id=name("draw"),
            kind="management-zone",
            geometry=json.loads(SQUARE),
            saved_by=w.sub["owner"],
            **on,
        )
        await _put(w, "onboarding_responses", farmer_id=name("farmer"), answers={}, **on)
        await _put(
            w,
            "farm_operation_ledger",
            operation_id=name("op"),
            operation_type="irrigation",
            operation_date=today,
            cost_amount=10.0,
            **on,
        )
        if key == "nowhere":
            continue
        await _put(
            w,
            "harvest_lots",
            harvest_lot_id=name("lot"),
            harvest_date=today,
            quantity_kg=100,
            **on,
        )
        await _put(w, "crop_rotations", rotation_id=name("rot"), crop="wheat", **on)
        await _put(w, "crop_kc_timeseries", crop_id=name("kc"), season_id="s1", kc_mid=1.1, **on)
        await _put(w, "activities", activity_id=name("act"), activity_type="scouting", **on)
        await _put(w, "field_boundaries", field_name=name("edge"), geom=SQUARE, **on)
        for other in {"a", "b", "none"} - {key}:
            await _put(w, "field_boundary_graph", neighbor_field_id=w.field[other], **on)
        snapshot = await w.admin.fetchval(
            "INSERT INTO field_evidence_snapshots (tenant_id, field_id, recommendation_hash,"
            " evidence_graph) VALUES ($1::uuid, $2, $3, '{\"nodes\": []}') RETURNING id",
            w.tenant,
            w.field[key],
            name("snap"),
        )
        await _put(
            w,
            "evidence_graph_nodes",
            snapshot_id=snapshot,
            node_id=name("node"),
            node_type="ndvi",
            status="missing",
            **on,
        )
        await _put(
            w,
            "imagery_automation_fields",
            bbox_west=44.0,
            bbox_south=15.0,
            bbox_east=44.01,
            bbox_north=15.01,
            **on,
        )
    ids["raster"] = raster_ids
    return ids


FEATURES = (
    "FEATURE_OPERATIONS_WALL",
    "FEATURE_DEVICE_TWIN",
    "FEATURE_FARM_OPERATIONS_LEDGER",
    "FEATURE_DECISION_CONFIDENCE",
    "FEATURE_REPLAY_MAP",
)


@pytest.fixture
def delegated_records(monkeypatch):
    """Only the application pool assumes the platform caller. World seeds via its admin."""
    app_dsn, cleanup = asyncio.run(create_platform_test_login(DSN))
    try:
        monkeypatch.setattr(farm_harness, "DSN", app_dsn)
        yield
    finally:
        asyncio.run(cleanup())


def _records_run(monkeypatch, flag, case):
    async def with_records(w):
        for feature in FEATURES:
            w.mp.setenv(feature, "1")
        await case(w, await _recorded(w))

    _run(monkeypatch, flag, with_records)


def _of(ids: dict[str, str], text: str) -> set[str]:
    return {key for key, one in ids.items() if one in text}


@FLAGS
@pytest.mark.parametrize(
    "path, kind",
    [
        ("/api/v1/alerts", "alert"),
        ("/api/v1/indicators/dashboard", "alert"),
        ("/api/v1/devices", "dev"),
        ("/api/v1/devices/fleet-health", "dev"),
        ("/api/v1/devices/twin", "dev"),
        ("/api/v1/documents", "doc"),
        ("/api/v1/harvest-lots", "lot"),
        ("/api/v1/farm-ledger/operations", "op"),
        (f"{GIS}/stac/search", "scene"),
        (f"{GIS}/mosaicjson", "scene"),
        (f"{GIS}/scene-ranking", "scene"),
    ],
)
def test_a_list_of_records_leaves_out_the_other_farm(monkeypatch, path, kind, flag):
    async def case(w, ids):
        for who, seen in SEEN.items():
            answer = await w.ask(who, "GET", path)
            assert answer.status_code == 200, (who, answer.text[:300])
            every = set(ids[kind])
            seen = _seen_lots(who, flag) if kind == "lot" else seen if flag else every
            assert _of(ids[kind], answer.text) == seen & every, who

    _records_run(monkeypatch, flag, case)


@FLAGS
def test_a_devices_surveyed_place_is_told_inside_its_own_field_only(monkeypatch, flag):
    async def case(w, ids):
        await w.admin.execute(
            "UPDATE fields SET geometry = $2::jsonb WHERE field_id = ANY($1)",
            list(w.field.values()), SQUARE,
        )  # fmt: skip
        spots = {"a": (44.005, 15.005), "b": (44.5, 15.005)}
        for key, (lon, lat) in spots.items():
            place = {"tenant_id": str(w.tenant), "device_id": ids["dev"][key], "verified": True}
            place |= {"field_id": w.field[key], "crs": "EPSG:4326", "lon": lon, "lat": lat}
            await w.admin.execute(
                "UPDATE iot_devices SET metadata = jsonb_build_object('installation', $2::jsonb)"
                " WHERE device_id = $1",
                ids["dev"][key], json.dumps(place | {"height_m": 2}),
            )  # fmt: skip
        path = "/api/v1/devices"
        for who, seen in SEEN.items():
            assert "installation" not in (await w.ask(who, "GET", path)).text
            rows = await w.ok(who, "GET", path + "?include_installation=true")
            told = {r["device_id"]: (r["installation"], r["installation_refused"]) for r in rows}
            expected = {
                "a": ({"lon": 44.005, "lat": 15.005, "height_m": 2}, False),
                "b": (None, True),
                "none": (None, False),
                "nowhere": (None, False),
            }
            for key, one in ids["dev"].items():
                assert told.get(one) == (expected[key] if key in seen or not flag else None), who

    _records_run(monkeypatch, flag, case)


def test_a_device_that_fell_silent_while_the_list_waited_is_told_offline(monkeypatch):
    async def case(w):
        from api.routers.devices import _DEVICE_ONLINE_WINDOW_MIN as window

        device = f"beat-{w.tag}"
        await _put(w, "iot_devices", device_id=device, name="d", type="other")
        # The last heartbeat counts for two more seconds.
        ends = await w.admin.fetchval(
            "UPDATE iot_devices SET last_seen_at = clock_timestamp() + interval '2 s'"
            " - make_interval(mins => $2) WHERE device_id = $1"
            " RETURNING last_seen_at + make_interval(mins => $2)",
            device, window,
        )  # fmt: skip

        async def online() -> bool:
            rows = await w.ok("owner", "GET", "/api/v1/devices")
            return next(row["online"] for row in rows if row["device_id"] == device)

        assert await online() is True
        async with w.admin.transaction():
            await w.admin.execute("LOCK TABLE iot_devices IN ACCESS EXCLUSIVE MODE")
            asked = asyncio.create_task(online())
            await _until_it_waits(w, asked)
            assert await w.admin.fetchval("SELECT clock_timestamp() < $1", ends)
            await w.admin.execute("SELECT pg_sleep_until($1::timestamptz + interval '50 ms')", ends)
        assert await asked is False

    _run(monkeypatch, "on", case)


def test_the_picture_of_a_day_in_the_timeline_is_of_a_product_that_is_ready(monkeypatch):
    async def case(w):
        from datetime import UTC, datetime

        from api.routers import field_workspace_imagery

        async def raster(field_id, **_asked):
            day = {"date": datetime.now(UTC).date().isoformat(), "indices": ["ndvi", "truecolor"]}
            return {"dates": [{**day, "has_cog": True, "ready_indices": ["ndvi"]}]}

        w.mp.setattr(field_workspace_imagery, "get_available_dates", raster)
        path = f"/api/v1/fields/{w.field['a']}/imagery/timeline"
        (day,) = (await w.ok("owner", "GET", path))["items"]
        assert (day["indices"], day["ready_indices"]) == (["ndvi", "truecolor"], ["ndvi"])
        assert day["thumbnail_index"] == "ndvi"
        assert "?index=ndvi&" in day["thumbnail_url"]

    _run(monkeypatch, "on", case)


def test_a_boundary_is_read_once_per_field_and_as_it_is_now(monkeypatch):
    async def case(w):
        import asyncpg

        read, fetch = [], asyncpg.Connection.fetch

        async def watched(connection, sql, *args, **kw):
            if "geometry" in sql:
                read.append((*args, "tenant_id = $2" in sql))
            return await fetch(connection, sql, *args, **kw)

        # d5 stands on a field and has no record.
        on = {"field_id": w.field["none"]}
        await _put(w, "iot_devices", device_id=f"d5-{w.tag}", name="d", type="other", **on)
        w.mp.setattr(asyncpg.Connection, "fetch", watched)
        await w.ok("owner", "GET", "/api/v1/devices", include_installation=True)
        assert read == []
        place = {"tenant_id": w.tenant, "verified": True, "crs": "EPSG:4326", "height_m": 2}
        spots = [
            ("d1", "a", 44.005),
            ("d2", "a", 44.006),
            ("d3", "b", 44.005),
            ("d4", None, 44.005),
        ]
        for device, key, lon in spots:
            row = {"device_id": f"{device}-{w.tag}", "field_id": w.field.get(key)}
            record = {"installation": place | row | {"lon": lon, "lat": 15.005}}
            await _put(w, "iot_devices", name="d", type="other", metadata=record, **row)

        async def told(**asked) -> dict:
            rows = await w.ok("owner", "GET", "/api/v1/devices", **asked)
            return {r["device_id"][:2]: r.get("installation", "unsaid") for r in rows}

        async def bound(key: str, geometry: str):
            await w.admin.execute(
                "UPDATE fields SET geometry = $2::jsonb WHERE field_id = $1", w.field[key], geometry
            )

        await bound("a", SQUARE)
        assert set((await told()).values()) == {"unsaid"} and read == []
        spot = {"lat": 15.005, "height_m": 2}
        inside = {"d1": spot | {"lon": 44.005}, "d2": spot | {"lon": 44.006}}
        nobody = dict.fromkeys(["d3", "d4", "d5"])
        # Field B has no boundary yet, d4 is on no field. One question for the four, by tenant.
        assert await told(include_installation=True) == inside | nobody
        assert read == [(sorted([w.field["a"], w.field["b"]]), w.tenant, True)]
        await bound("a", SQUARE.replace("44.0", "45.0"))
        await bound("b", SQUARE)
        assert await told(include_installation=True) == {
            **dict.fromkeys(inside), **nobody, "d3": spot | {"lon": 44.005}
        }  # fmt: skip

    _run(monkeypatch, None, case)


# ── the terrain of a field: what a person entered and what the model measured ──────────────────
SURFACE = {"rows_m": [[1, 2], [3, None]], "dx_m": 30, "dy_m": 30}
MODEL = {
    "computed": True,
    "source": "dem",
    "surface": SURFACE,
    "terrain_source": {"vertical_datum": "EGM2008"},
    "elevation_m": {"min": 1190, "max": 1210, "mean": 1200},
    "slope_deg": {"min": 0, "max": 2, "mean": 1},
    "dominant_aspect": "N",
}
ENTERED = {"elevation_m": 77, "slope_pct": 3, "aspect": "S"}


def _terrain(monkeypatch, case, answer=MODEL, flag=None, **entered):
    """``case(ask, asked, field)`` with raster's ``answer`` and the numbers a person entered."""

    async def world(w):
        from api.routers import fields

        field, asked = w.field["a"], []
        await w.admin.execute(
            "UPDATE fields SET geometry = $2::jsonb, elevation_m = $3, slope_pct = $4, aspect = $5"
            " WHERE field_id = $1",
            field, SQUARE, *(entered.get(name) for name in ENTERED),
        )  # fmt: skip

        async def raster(field_id, **question):
            asked.append((field_id, question))
            if isinstance(answer, Exception):
                raise answer
            return {"field_id": field_id} | answer

        w.mp.setattr(fields, "raster_get_field_terrain", raster)

        async def ask(who="a", **question):
            return await w.ask(who, "GET", f"/api/v1/fields/{field}/terrain", **question)

        await case(ask, asked, w)

    _run(monkeypatch, flag, world)


def test_the_terrain_surface_comes_only_when_asked_for_and_in_one_read(monkeypatch):
    async def case(ask, asked, w):
        plain = (await ask()).json()
        assert "terrain_preview" not in plain and plain["dem_auto_fill"]["available"] is True
        question = {"tenant_id": w.tenant, "timeout_s": 20.0}
        assert asked == [(w.field["a"], question)]
        asked.clear()
        shown = (await ask(include_surface=True)).json()
        assert asked == [(w.field["a"], question | {"include_surface": True})]
        assert shown["elevation"]["elevation_m"] == 1200
        assert shown["terrain_preview"]["surface"] == SURFACE
        assert "surface" not in shown["dem_auto_fill"]["computed"]

    _terrain(monkeypatch, case)


@pytest.mark.parametrize(
    "names", [["elevation_m", "slope_pct", "aspect"], ["elevation_m"], ["aspect"]]
)
def test_entered_terrain_numbers_stay_and_the_surface_travels_beside_them(monkeypatch, names):
    async def case(ask, asked, w):
        plain = (await ask()).json()
        assert plain["elevation"].get("elevation_m") == (77 if "elevation_m" in names else None)
        assert asked == []  # one entered number is enough
        shown = (await ask(include_surface=True)).json()
        assert shown["elevation"] == plain["elevation"]
        assert shown["terrain_preview"] == {
            "field_id": w.field["a"],
            "surface": SURFACE,
            "source": {"vertical_datum": "EGM2008"},
        }
        filled = shown["dem_auto_fill"]
        assert (filled["available"], filled["computed"]) == (False, None)

    _terrain(monkeypatch, case, **{name: ENTERED[name] for name in names})


@pytest.mark.parametrize("who,status", [("owner", 200), ("a", 200), ("nobody", 404)])
def test_the_terrain_of_another_farm_is_not_found_and_not_asked_of_raster(monkeypatch, who, status):
    async def case(ask, asked, w):
        assert (await ask(who, include_surface=True)).status_code == status
        assert len(asked) == (status == 200)

    _terrain(monkeypatch, case, flag="on")


@pytest.mark.parametrize(
    "answer",
    [
        {**MODEL, "field_id": "another"},
        {"computed": False, "source": "dem-not-configured", "surface": SURFACE},
        {key: value for key, value in MODEL.items() if key != "surface"},
        RuntimeError("raster is away"),
    ],
    ids=["another field", "not computed", "no surface", "no answer"],
)
def test_no_terrain_surface_without_a_measured_one_for_this_field(monkeypatch, answer):
    async def case(ask, asked, w):
        shown = await ask(include_surface=True)
        assert shown.status_code == 200 and len(asked) == 1
        assert "terrain_preview" not in shown.json()
        # Nor a number: only the model that has no surface measured this field's height.
        measured = isinstance(answer, dict) and answer["computed"] and "field_id" not in answer
        told = (await ask()).json()
        assert told["elevation"].get("elevation_m") == (1200 if measured else None)
        assert told["dem_auto_fill"]["available"] is measured

    _terrain(monkeypatch, case, answer)


@pytest.mark.parametrize("entered", [{}, {"elevation_m": 77}], ids=["nothing", "a height"])
def test_a_terrain_refusal_keeps_its_reason_whatever_was_entered(monkeypatch, entered):
    refusal = {
        "computed": False,
        "source": "field-outside-dem",
        "reason": "outside",
        "user_message": "الحقل خارج النموذج",
    }

    async def case(ask, asked, w):
        shown = (await ask(include_surface=True)).json()
        filled = shown["dem_auto_fill"]
        assert (filled["source"], filled["reason"]) == ("field-outside-dem", "outside")
        assert filled["computed"]["user_message"] == refusal["user_message"]
        assert "FIELD_DEM_PATH" not in filled["note_ar"]
        assert shown["elevation"].get("elevation_m") == entered.get("elevation_m")

    _terrain(monkeypatch, case, refusal, **entered)


@FLAGS
def test_one_record_is_read_on_a_granted_farm_only(monkeypatch, flag):
    async def case(w, ids):
        nothing = {
            "/api/v1/documents/{doc}": (404, "المستند غير موجود"),
            "/api/v1/harvest-lots/{lot}/traceability": (
                404,
                "دفعة الحصاد غير موجودة ضمن هذا المستأجِر",
            ),
            GIS + "/rasters/{raster}/tilejson.json": (404, "Raster not found"),
            GIS + "/rasters/{raster}/tiles/1/1/1.png": (404, "Raster not found"),
        }
        for path, missing in nothing.items():
            kind = path.split("{")[1].split("}")[0]
            for key, one in ids[kind].items():
                for who, seen in SEEN.items():
                    answer = await w.ask(who, "GET", path.format(**{kind: one}))
                    if key in (_seen_lots(who, flag) if kind == "lot" else seen) or (
                        kind != "lot" and not flag
                    ):
                        assert answer.status_code != 404, (path, who, key)
                    else:
                        assert _code(answer) == missing, (path, who, key)
        # These say "nothing" with 200, as for a field or a device that does not exist.
        for path, kind in (
            ("/api/v1/devices/{dev}/telemetry", "read"),
            ("/api/v1/agro/kc-timeseries/{field}", "kc"),
            ("/api/v1/fields/{field}/rotations", "rot"),
            ("/api/v1/fields/{field}/seasons", "sea"),
            ("/api/v1/fields/{field}/phenology", "sea"),
            ("/api/v1/fields/{field}/evidence-graph/latest", "snap"),
            ("/api/v1/fields/{field}/evidence-graph/timeline", "snap"),
            ("/api/v1/fields/{field}/evidence-graph/nodes", "node"),
        ):
            for key, one in ids[kind].items():
                at = path.format(dev=ids["dev"][key], field=w.field.get(key))
                for who, seen in SEEN.items():
                    answer = await w.ask(who, "GET", at)
                    told = key in seen or not flag
                    assert (one in answer.text) is told, (path, who, key)
                    if path.endswith("/seasons"):  # this one says that it does not know the field
                        assert answer.status_code == (200 if told else 404), (path, who, key)

    _records_run(monkeypatch, flag, case)


@FLAGS
def test_a_fields_neighbour_on_another_farm_is_not_named(monkeypatch, flag):
    async def case(w, ids):
        for who, seen in SEEN.items():
            for key, field in w.field.items():
                shown = await w.ok(who, "GET", f"/api/v1/fields/{field}/boundary-graph")
                told = {n["neighbor_field_id"] for n in shown["neighbors"]}
                there = {k for k in w.field if k != key}
                if flag:
                    there = there & seen if key in seen else set()
                assert told == {w.field[k] for k in there}, (who, key)

    _records_run(monkeypatch, flag, case)


@FLAGS
def test_the_counts_are_of_the_records_that_are_seen(monkeypatch, flag):
    """A record that names no field is counted for the owner alone: a number that no list explains
    would tell a manager of a row whose farm nobody can say."""

    async def case(w, ids):
        every = SEEN["owner"]
        for who, seen in SEEN.items():
            seen = seen if flag else every
            on_field = len(seen - {"nowhere"})
            wall = await w.ok(who, "GET", "/api/v1/operations/summary")
            assert wall["totals"]["active_alerts"] == wall["totals"]["iot_devices"] == len(seen)
            assert wall["alerts"]["by_severity"]["warning"] == len(seen), who
            newest = next(k for k in ("b", "nowhere", "a", "none") if k in seen)
            at = await w.admin.fetchval(
                "SELECT created_at FROM alerts WHERE alert_id = $1", ids["alert"][newest]
            )
            assert wall["last_activity_at"] == at.isoformat(), who
            farm = await w.ok(who, "GET", "/api/v1/reports/farm-summary")
            assert farm["open_alerts_count"] == len(seen), who
            assert farm["activities_by_status"] == ({"planned": on_field} if on_field else {})
            learned = await w.ok(who, "GET", "/api/v1/policy-learning/threshold-suggestions")
            assert learned["outcomes_considered"] == len(seen)
            graph = await w.ok(who, "GET", "/api/v1/evidence-graph/analytics")
            assert graph["fields_analyzed"] == on_field
            told = await w.ok(who, "GET", "/api/v1/onboarding/responses")
            assert len(told["responses"]) == len(seen)
            for key, field in w.field.items():
                told = await w.ok(who, "GET", "/api/v1/onboarding/responses", field_id=field)
                assert len(told["responses"]) == (key in seen), (who, key)
                compared = await w.ask(
                    who,
                    "GET",
                    f"/api/v1/agro/kc-timeseries/{field}/compare",
                    crop_id=ids["kc"][key],
                    current_season="s1",
                    previous_season="s1",
                )
                assert compared.status_code == (200 if key in seen else 404), (who, key)
            spent = await w.ok(who, "GET", "/api/v1/farm-ledger/summary")
            told = spent["summary"]
            assert (told["operation_count"], told["total_cost"]) == (len(seen), 10.0 * len(seen))

        # The write is another role's, which this one may not take; field a is tracked already.
        from api.routers import automation

        async def tracked_already(conn, **named):
            assert (named["field_id"], named["tenant_id"]) == (w.field["a"], w.tenant)

        w.mp.setattr(automation.imagery_automation, "register_on_connection", tracked_already)
        body = {"field_id": w.field["a"], "bbox": [44.0, 15.0, 44.01, 15.01]}
        tracked = await w.ok("a", "POST", "/api/v1/automation/imagery/register-field", body)
        assert tracked["total_tracked"] == (2 if flag else 3)

    _records_run(monkeypatch, flag, case)


RECORD_TABLES = (
    "alerts",
    "iot_devices",
    "device_telemetry",
    "documents",
    "harvest_lots",
    "custody_chain_events",
    "crop_kc_timeseries",
    "field_boundaries",
    "drawing_features",
    "onboarding_responses",
    "geometry_locks",
    "geometry_editing_sessions",
    "events",
)


async def _records(w: World) -> dict:
    return {
        table: await w.admin.fetchval(
            f"SELECT md5(coalesce(string_agg(t::text, '|' ORDER BY t::text), '')) FROM {table} t"
            " WHERE tenant_id::text = $1",
            w.tenant,
        )
        for table in RECORD_TABLES
    }


NO_LOT = (404, "harvest_lot_not_found")


def _record_writes(w: World, ids, key: str) -> list[tuple]:
    """``(method, path, body, the answer for a row that does not exist)`` on one field's records."""
    from datetime import UTC, datetime

    edge = (404, "لا حدّ لهذا الحقل ضمن هذا المستأجِر")
    draw = (404, "drawing_feature_not_found")
    now = datetime.now(UTC).isoformat()
    out = [
        (
            "PATCH",
            f"/api/v1/alerts/{ids['alert'][key]}/acknowledge",
            None,
            (404, "التنبيه غير موجود ضمن هذا المستأجِر"),
        ),
        (
            "POST",
            f"/api/v1/devices/{ids['dev'][key]}/telemetry",
            {"sensor_type": "other", "value": 1},
            (404, "الجهاز غير مسجّل"),
        ),
        ("PATCH", f"/api/v1/drawing-features/{ids['draw'][key]}", {"draft": False}, draw),
        ("DELETE", f"/api/v1/drawing-features/{ids['draw'][key]}", None, draw),
    ]
    if key == "nowhere":
        return out
    at = f"/api/v1/fields/{w.field[key]}/boundary"
    return out + [
        (
            "POST",
            f"/api/v1/harvest-lots/{ids['lot'][key]}/custody-events",
            {"event_type": "storage", "occurred_at": now},
            NO_LOT,
        ),
        ("PATCH", f"{at}/review", {"review_status": "approved"}, edge),
        ("POST", f"{at}/score", {}, edge),
        ("POST", f"{at}/clean", {}, edge),
    ]


@pytest.mark.parametrize("key", ["b", "none", "nowhere"])
@pytest.mark.usefixtures("delegated_records")
def test_a_record_is_changed_on_a_granted_farm_only(monkeypatch, key):
    async def case(w, ids):
        before = await _records(w)
        for who in ("a", "nobody"):
            for method, path, body, missing in _record_writes(w, ids, key):
                # A field with no farm is seen by all and written by the owner. A drawing or a
                # harvest lot on it answers as one that is not there, which is what its route says.
                hidden = "drawing" in path or missing == NO_LOT
                told = NO_FARM if key == "none" and not hidden else missing
                assert _code(await w.ask(who, method, path, body)) == told, (who, path)
        assert await _records(w) == before
        for method, path, body, _missing in _record_writes(w, ids, key):
            answer = await w.ask("owner", method, path, body)
            assert answer.status_code in (200, 201), (path, answer.text[:300])

    _records_run(monkeypatch, "on", case)


@pytest.mark.parametrize("flag, key", [("on", "a"), (None, "b"), (None, "nowhere")])
@pytest.mark.usefixtures("delegated_records")
def test_a_record_is_changed_by_who_may_change_it(monkeypatch, flag, key):
    async def case(w, ids):
        for method, path, body, missing in _record_writes(w, ids, key):
            answer = await w.ask("a", method, path, body)
            if missing == NO_LOT and key != "a":  # the switch does not open a harvest lot
                assert _code(answer) == NO_LOT
            else:
                assert answer.status_code in (200, 201), (path, answer.text[:300])

    _records_run(monkeypatch, flag, case)


async def _visitor(w: World) -> str:
    """A manager of farm A under the id the auth service gives: ``users.id``, a number in text."""
    from core.canonical_schemas import UserRole, UserSchema

    w.sub["guest"] = str(uuid.uuid4().int % 2_000_000_000)
    user = UserSchema(
        user_id=w.sub["guest"], tenant_id=w.tenant, role=UserRole.MANAGER, name_ar="م"
    )
    w.headers["guest"] = {"Authorization": f"Bearer {_platform().create_token(user)}"}
    await w.grant("guest", "a")
    return "guest"


@FLAGS
@pytest.mark.usefixtures("delegated_records")
def test_a_budget_line_is_not_taken_over_from_another_season(monkeypatch, flag):
    async def case(w, ids):
        path = "/api/v1/farm-ledger/budgets"

        def line(key, cost):
            return {
                "budget_line_id": f"line-{w.tag}",
                "season_id": ids["sea"][key],
                "category": "seed",
                "planned_cost": cost,
            }

        for cost in (90, 100):  # who may write the season may change its line
            assert (
                await w.ask("owner", "POST", path, {"lines": [line("b", cost)]})
            ).status_code == 201
        for who in ("a", "owner"):
            answer = await w.ask(who, "POST", path, {"lines": [line("a", 1)]})
            assert _code(answer) == (409, "budget_line_not_in_this_season"), who
        kept = await w.admin.fetch(
            "SELECT season_id, planned_cost::int FROM farm_season_budget_lines"
            " WHERE tenant_id = $1::uuid",
            w.tenant,
        )
        assert [tuple(row) for row in kept] == [(ids["sea"]["b"], 100)]

    _records_run(monkeypatch, flag, case)


@FLAGS
@pytest.mark.usefixtures("delegated_records")
def test_a_new_record_is_placed_on_a_granted_farm_only(monkeypatch, flag):
    async def case(w, ids):
        from api.routers import weather

        async def nothing(*args, **kwargs):
            return {}

        async def sample(*args, **kwargs):
            return {}, "fresh", 0, None

        w.mp.setattr(weather, "weather_operation_plan", nothing)
        w.mp.setattr(weather, "_get_weather_sample_cached", sample)
        w.mp.setattr(weather, "derive_weather_alerts", lambda *a: {})
        w.mp.setattr(
            weather,
            "weather_alert_rows_to_persist",
            lambda *a: [
                {
                    "alert_type": "frost_risk",
                    "severity": "warning",
                    "title_ar": "ص",
                    "message_ar": "",
                }
            ],
        )
        who = await _visitor(w)
        kc = {"crop_id": "wheat", "season_id": "s2", "kc_mid": 1.0}
        new = [
            ("/api/v1/alerts", {"alert_type": "other", "severity": "info"}, NO_SUCH_FIELD, True),
            ("/api/v1/devices", {"name": "n", "type": "other"}, NO_FIELD, True),
            ("/api/v1/documents", {"category": "other", "title": "n"}, NO_FIELD, True),
            ("/api/v1/onboarding/responses", {"answers": {}}, NO_FIELD, False),
            ("/api/v1/agro/kc-timeseries", kc, NO_FIELD, False),
            ("/api/v1/weather/alerts/notify", {"lat": 15.0, "lon": 44.0}, NO_FIELD, False),
            (f"{GIS}/locks", {}, NO_FIELD, False),
            (f"{GIS}/editing-sessions", {}, NO_FIELD, False),
            (f"{GIS}/editing-sessions/undo-redo", {"action": "undo"}, NO_FIELD, False),
        ]
        before = await _records(w)
        for path, body, missing, may_name_none in new if flag else ():
            for field, told in ((w.field["b"], missing), (w.field["none"], NO_FARM)):
                answer = await w.ask(who, "POST", path, {**body, "field_id": field})
                assert _code(answer) == told, (path, answer.text[:300])
            if may_name_none:
                assert _code(await w.ask(who, "POST", path, body)) == NO_FARM, path
        analyze = "/api/v1/field-intelligence/analyze"
        if flag:
            answer = await w.ask(who, "POST", analyze, field_id=w.field["b"])
            assert _code(answer) == NO_FIELD
        assert await _records(w) == before
        for path, body, _missing, may_name_none in new:
            fields = [w.field["a" if flag else "b"]]
            # Anyone may answer the first questionnaire, before there is a field.
            if "onboarding" in path or (may_name_none and not flag):
                fields.append(None)
            for field in fields:
                answer = await w.ask(who, "POST", path, {**body, "field_id": field})
                assert answer.status_code in (200, 201), (path, field, answer.text[:300])
        # The lock is the one person's, whoever else asks: nobody takes or releases it.
        locked = w.field["a" if flag else "b"]
        for other in ("a2", "owner"):
            if not flag or other == "owner":
                taken = await w.ask(other, "POST", f"{GIS}/locks", {"field_id": locked})
                assert taken.status_code == 409, taken.text[:300]
            answer = await w.ok(other, "DELETE", f"{GIS}/locks/{locked}")
            assert answer == {"released": False}, other
        assert await w.ok(who, "DELETE", f"{GIS}/locks/{locked}") == {"released": True}
        undone = await w.ok(
            who,
            "POST",
            f"{GIS}/editing-sessions/undo-redo",
            {"field_id": locked, "action": "push", "event": {"id": 1}},
        )
        assert undone["can_undo"] is True
        mine = (await w.ok(who, "GET", "/api/v1/onboarding/responses"))["responses"]
        assert None in [one["field_id"] for one in mine]

    _records_run(monkeypatch, flag, case)


@FLAGS
def test_a_drawing_that_names_no_field_yet_is_its_authors(monkeypatch, flag):
    async def case(w, ids):
        shape = {"kind": "management-zone", "geometry": json.loads(SQUARE)}
        path = "/api/v1/drawing-features"
        looked = await w.ok("a", "POST", f"{path}/validate", {"feature": shape})
        # Four zones lie there; without a field the check looks at those the caller may see.
        overlaps = [i for i in looked["issues"] if "overlap" in i["code"]]
        assert (looked["overlapCount"], bool(overlaps)) == ((2 if flag else 4), True), looked
        await w.admin.execute("DELETE FROM drawing_features WHERE tenant_id = $1::uuid", w.tenant)
        mine = await w.ask("a", "POST", path, shape)
        assert mine.status_code == 201, mine.text[:300]
        at = f"{path}/{mine.json()['id']}"
        theirs = await w.ask("a2", "PATCH", at, {"draft": False})
        assert theirs.status_code == (404 if flag else 200)
        again = await w.ask("a2", "POST", path, {**shape, "id": mine.json()["id"]})
        assert again.status_code == (409 if flag else 201), again.text[:300]
        farmless = {**shape, "properties": {"fieldId": w.field["none"]}}
        drawn = await w.ask("a", "POST", path, farmless)
        if flag:
            assert _code(drawn) == NO_FARM
            assert (
                _code(await w.ask("a", "PATCH", at, {"properties": farmless["properties"]}))
                == NO_FARM
            )
        else:
            assert drawn.status_code == 201, drawn.text[:300]
        taken = {"properties": {"fieldId": w.field["a"]}}
        assert (await w.ok("a", "PATCH", at, taken))["properties"]["fieldId"] == w.field["a"]
        await w.ok("a2", "DELETE", at)

    _records_run(monkeypatch, flag, case)


@FLAGS
def test_a_ledger_operation_on_a_farm_alone_follows_that_farm(monkeypatch, flag):
    async def case(w, ids):
        from datetime import date

        for key in ("a", "b"):
            await _put(
                w,
                "farm_operation_ledger",
                operation_id=f"farm-{key}-{w.tag}",
                operation_type="other",
                operation_date=date.today(),
                farm_id=w.farm[key],
            )
        # The field decides when there is one, whatever farm the row names beside it.
        await _put(
            w,
            "farm_operation_ledger",
            operation_id=f"farm-both-{w.tag}",
            operation_type="other",
            operation_date=date.today(),
            farm_id=w.farm["a"],
            field_id=w.field["b"],
        )
        every = {"a", "b", "both"}
        for who, seen in (("owner", every), ("a", {"a"}), ("nobody", set())):
            shown = await w.ok(who, "GET", "/api/v1/farm-ledger/operations")
            told = {e["operation_id"] for e in shown["entries"] if e["farm_id"]}
            seen = seen if flag else every
            assert told == {f"farm-{key}-{w.tag}" for key in seen}, who

    _records_run(monkeypatch, flag, case)


@FLAGS
def test_the_devices_and_the_replay_of_another_field_are_not_told(monkeypatch, flag):
    async def case(w, ids):
        for who in ("owner", "a", "nobody"):
            for key in ("a", "b"):
                at = f"/api/v1/fields/{w.field[key]}"
                hidden = flag and key not in SEEN[who]
                for path in ("decision-confidence", "agronomic-replay"):
                    answer = await w.ask(who, "GET", f"{at}/{path}")
                    assert answer.status_code == (404 if hidden else 200), (who, key, path)

    _records_run(monkeypatch, flag, case)


# ── the offline journal ──────────────────────────────────────────────────────────────────────
SYNC = "/api/v1/sync"
JOURNAL = ("offline_pending_ops", "offline_synced_operations")


def _edit(field, name) -> dict:
    payload = {"field_id": field, "name": name, "base_version": 1}
    return {"op_id": str(uuid.uuid4()), "kind": "field.update", "payload": payload}


def _seen_there(field) -> dict:
    payload = {"field_id": field, "observable_id": "leaf_colour", "value": 1}
    return {"op_id": str(uuid.uuid4()), "kind": "observation_create", "payload": payload}


async def _names(w: World) -> dict[str, str]:
    rows = await w.admin.fetch(
        "SELECT field_id, name FROM fields WHERE tenant_id = $1::uuid", w.tenant
    )
    names = {row["field_id"]: row["name"] for row in rows}
    return {key: names[field] for key, field in w.field.items()}


async def _journal(w: World) -> set[str]:
    return {
        str(row["op_id"])
        for table in JOURNAL
        for row in await w.admin.fetch(
            f"SELECT op_id FROM {table} WHERE tenant_id = $1::uuid", w.tenant
        )
    }


def _waiting(w: World, who: str, operation: dict) -> None:
    """``operation`` of ``who``, taken in earlier and not carried out yet."""
    from api.platform_runtime import _OFFLINE_QUEUE
    from core.offline_first import record_operation_offline

    record_operation_offline(
        _OFFLINE_QUEUE,
        tenant_id=w.tenant,
        user_id=w.sub[who],
        kind=operation["kind"],
        payload=operation["payload"],
    ).op_id = operation["op_id"]


@FLAGS
def test_a_waiting_edit_is_carried_out_for_its_author_not_under_another_persons_farms(
    monkeypatch, flag
):
    async def case(w):
        await w.grant("nobody", "b")
        edit = _edit(w.field["a"], "renamed")
        _waiting(w, "a", edit)
        for who in ("nobody", "owner"):
            answer = await w.ok(who, "POST", SYNC, {"operations": [_seen_there(w.field["b"])]})
            assert answer["conflicted"] == 0
            changed = (await _names(w))["a"] == "renamed"
            assert changed is (flag is None), who
            if flag:  # nor does it stand in the way of what the other person sent
                assert answer["synced"] == 1 and edit["op_id"] not in answer["op_status"]
        # With the flag off the edit took the first turn, so the owner's own record still waits.
        left = await w.ok("owner", "POST", SYNC, {"operations": []})
        assert left["synced"] == (0 if flag else 1)
        # A record of what he saw needs no one's farms: whoever syncs next stores it, in its turn.
        seen = _seen_there(w.field["a"])
        _waiting(w, "a", seen)
        answer = await w.ok("nobody", "POST", SYNC, {"operations": []})
        assert answer["op_status"] == {seen["op_id"]: "synced"}
        assert seen["op_id"] in await _journal(w)
        answer = await w.ok("a", "POST", SYNC, {"operations": [edit]})
        assert answer["op_status"][edit["op_id"]] == ("applied" if flag else "synced")
        assert (await _names(w))["a"] == "renamed"

    _run(monkeypatch, flag, case)


@FLAGS
@pytest.mark.parametrize(
    "kind, what", [("observation_create", "observable_id"), ("activity_complete", "activity_id")]
)
def test_a_record_still_waiting_is_not_replaced_by_another_persons(monkeypatch, flag, kind, what):
    async def case(w):
        import api.offline_sync_db as store

        await w.grant("nobody", "a")
        keep = store.persist_synced_operation

        async def fails(*args, **kwargs):
            raise RuntimeError("the store is away for a moment")

        def record(value):
            payload = {"field_id": w.field["a"], what: "same", "value": value}
            payload["measured_at"] = "2026-12-25T06:00:00Z"
            return {"op_id": str(uuid.uuid4()), "kind": kind, "payload": payload}

        first, other, corrected = record(1), record(2), record(3)
        w.mp.setattr(store, "persist_synced_operation", fails)
        answer = await w.ok("a", "POST", SYNC, {"operations": [first]})
        assert answer["op_status"] == {first["op_id"]: "queued"}
        answer = await w.ok("nobody", "POST", SYNC, {"operations": [other]})
        assert answer["superseded"] == 0 and answer["queued"] == 1
        # The author's own newer record does replace the waiting one.
        answer = await w.ok("a", "POST", SYNC, {"operations": [corrected]})
        assert answer["superseded"] == 1
        w.mp.setattr(store, "persist_synced_operation", keep)
        for who in ("nobody", "a", "nobody", "a"):
            await w.ok(who, "POST", SYNC, {"operations": []})
        stored = await w.admin.fetch(
            "SELECT op_id, user_id FROM offline_synced_operations WHERE tenant_id = $1::uuid",
            w.tenant,
        )
        assert {str(row["op_id"]): str(row["user_id"]) for row in stored} == {
            other["op_id"]: w.sub["nobody"],
            corrected["op_id"]: w.sub["a"],
        }

    _run(monkeypatch, flag, case)


@FLAGS
def test_an_offline_operation_on_a_field_not_granted_is_neither_carried_out_nor_stored(
    monkeypatch, flag
):
    async def case(w):
        missing = f"fd-gone-{w.tag}"
        before = await _names(w)
        hidden = [_seen_there(w.field["b"]), _seen_there(missing), _edit(w.field["b"], "taken")]
        farmless = _edit(w.field["none"], "taken")  # seen by everyone, written by the owner alone
        own = [_edit(w.field["a"], "mine"), _seen_there(w.field["a"]), _seen_there(w.field["none"])]
        nameless = {"op_id": str(uuid.uuid4()), "kind": "observation_create", "payload": {"n": 1}}
        sent = [*hidden, farmless, *own, nameless]
        answer = await w.ok("a", "POST", SYNC, {"operations": sent})
        status = answer["op_status"]
        done = {op["op_id"] for op in (*own, nameless)}
        assert status[own[0]["op_id"]] == "applied"
        if flag:
            refused = {op["op_id"] for op in (*hidden, farmless)}
            assert {op for op, state in status.items() if state == "forbidden"} == refused
            assert answer["forbidden"] == len(refused)
            assert await _names(w) == {**before, "a": "mine"}
            assert await _journal(w) == done
        else:
            assert (await _names(w))["b"] == "taken" and done <= await _journal(w)
        edit = _edit(w.field["b"], "the owner's")
        edit["payload"].pop("base_version")
        answer = await w.ok("owner", "POST", SYNC, {"operations": [edit]})
        assert answer["op_status"][edit["op_id"]] == "applied"

    _run(monkeypatch, flag, case)


def test_a_batch_that_stored_the_rest_beside_a_refusal_is_not_called_a_success(monkeypatch):
    async def case(w):
        kept, cites = _seen_there(w.field["a"]), _seen_there(w.field["a"])
        cites["payload"]["note"] = "ai_advice:624ee5a8-a3a1-4651-9af0-c4f99066fc24"
        answer = await w.ok("a", "POST", SYNC, {"operations": [kept, cites]})
        assert (answer["synced"], answer["queued"], answer["advice_refused"]) == (1, 0, 1)
        assert "✅" not in answer["reason_ar"]
        assert await _journal(w) == {kept["op_id"]}
        answer = await w.ok("a", "POST", SYNC, {"operations": [_seen_there(w.field["a"])]})
        assert "✅" in answer["reason_ar"]

    _run(monkeypatch, None, case)


def _observation(w: World, field) -> dict:
    return {
        "tenant_id": w.tenant,
        "field_id": field,
        "observable_id": "leaf_colour",
        "value": 1,
        "measured_at": "2026-12-25T06:00:00Z",
    }


@FLAGS
def test_an_observation_is_not_taken_for_a_field_not_granted(monkeypatch, flag):
    async def case(w):
        for field in (w.field["b"], f"fd-gone-{w.tag}"):
            answer = await w.ask("a", "POST", "/api/v1/observations", _observation(w, field))
            if flag:
                assert _code(answer) == (404, "field_not_found")
            else:
                assert answer.status_code == 200
        if flag:
            assert await _journal(w) == set()
        for field in (w.field["a"], None):
            stored = await w.ok("a", "POST", "/api/v1/observations", _observation(w, field))
            assert stored["op_id"] in await _journal(w)

    _run(monkeypatch, flag, case)


@FLAGS
def test_the_waiting_operations_counted_for_a_person_are_their_own(monkeypatch, flag):
    async def case(w):
        await w.ok("a", "POST", "/api/v1/observations", _observation(w, w.field["a"]))
        _waiting(w, "a", _edit(w.field["a"], "renamed"))
        for who, count in (("a", 2), ("owner", 2), ("nobody", 0 if flag else 2)):
            queue = (await w.ok(who, "GET", "/api/v1/sync/status"))["queue"]
            assert queue == {"queued": count, "size": count, "durable_pending": min(count, 1)}, who
            listed = await w.ok(who, "GET", "/api/v1/queue/status")
            assert listed["total_in_queue"] == count, who
            assert listed["by_kind"].get("field.update", 0) == min(count, 1), who

    _run(monkeypatch, flag, case)


def test_an_edit_that_waits_is_kept_while_its_author_has_lost_the_farm(monkeypatch):
    """Sent again meanwhile it is refused, not closed. Given back before the author's next request,
    it is carried out."""

    async def case(w):
        await w.grant("nobody", "b")
        edit = _edit(w.field["b"], "renamed")
        _waiting(w, "a", edit)
        answer = await w.ok("a", "POST", SYNC, {"operations": [edit]})
        assert answer["op_status"] == {edit["op_id"]: "forbidden"}
        assert (answer["forbidden"], answer["conflicted"]) == (1, 0)
        await w.grant("a", "b")
        answer = await w.ok("a", "POST", SYNC, {"operations": [edit]})
        assert answer["op_status"] == {edit["op_id"]: "applied"}
        assert (await _names(w))["b"] == "renamed"

    _run(monkeypatch, "on", case)


@FLAGS
def test_a_persons_own_operations_are_not_cut_off_behind_other_peoples(monkeypatch, flag):
    async def case(w):
        others = [_seen_there(w.field["b"]) for _ in range(3)]
        for operation in others:
            _waiting(w, "owner", operation)
        edit = _edit(w.field["a"], "renamed")
        answer = await w.ok("a", "POST", SYNC, {"operations": [edit]})
        assert len(answer["op_status"]) == 1
        assert (edit["op_id"] in answer["op_status"]) is (flag is not None)

    _run(monkeypatch, flag, case)


@pytest.mark.parametrize("down", ["no pool", "no answer"])
def test_while_the_farms_cannot_be_asked_nothing_is_taken_in(monkeypatch, down):
    async def case(w):
        import asyncpg
        from api.platform_runtime import _OFFLINE_QUEUE

        # Nobody listens on port 1: a real pool that cannot reach its server.
        away = asyncpg.create_pool("postgresql://nobody@127.0.0.1:1/none", min_size=0, max_size=1)
        w.mp.setattr(_platform(), "_DB_POOL", None if down == "no pool" else await away)
        operations = {"operations": [_edit(w.field["b"], "taken")]}
        for path, body in (
            (SYNC, operations),
            ("/api/v1/observations", _observation(w, w.field["b"])),
        ):
            assert (await w.ask("a", "POST", path, body)).status_code == 503
        assert _OFFLINE_QUEUE.operations(w.tenant) == []
        if down == "no pool":  # the owner is not asked for a farm
            assert (await w.ok("owner", "POST", SYNC, operations))["queued"] == 1

    _run(monkeypatch, "on", case)


def test_a_question_about_the_farms_that_breaks_is_no_answer(monkeypatch):
    """The database is there and the question fails: 503, and nothing is taken in unasked."""

    async def case(w):
        import os

        import asyncpg
        from api.platform_runtime import _OFFLINE_QUEUE

        gone = await asyncpg.create_pool(os.environ["TEST_DATABASE_URL"], min_size=0, max_size=1)
        await gone.close()
        unnamed = {k: v for k, v in _edit(w.field["b"], "taken").items() if k != "op_id"}
        with w.mp.context() as broken:
            broken.setattr(_platform(), "_DB_POOL", gone)
            for path, body in (
                (SYNC, {"operations": [unnamed]}),
                ("/api/v1/observations", _observation(w, w.field["b"])),
            ):
                answer = await w.ask("a", "POST", path, body)
                assert answer.status_code == 503, (path, answer.status_code, answer.text[:200])
            assert _OFFLINE_QUEUE.operations(w.tenant) == []
        assert await _journal(w) == set()

    _run(monkeypatch, "on", case)


def _restarted(w: World) -> None:
    """The platform started again: the queue in memory is gone, what is stored is not."""
    from api.platform_runtime import _OFFLINE_QUEUE

    _OFFLINE_QUEUE.reset(w.tenant)


async def _kept(w: World, op_id: str) -> set[tuple[str, str]]:
    """Who made the stored operation of this id, and the field name or value it carries."""
    rows = [
        row
        for table in JOURNAL
        for row in await w.admin.fetch(
            f"SELECT user_id, payload::text AS payload FROM {table} WHERE op_id = $1::uuid", op_id
        )
    ]
    return {(row["user_id"], json.loads(row["payload"]).get("value")) for row in rows}


@FLAGS
@pytest.mark.parametrize("restarted", [False, True], ids=["running", "restarted"])
def test_an_operation_id_answers_only_for_the_operation_it_was_given_to(
    monkeypatch, flag, restarted
):
    async def case(w):
        await w.grant("nobody", "a")
        first = _seen_there(w.field["a"])
        assert (await w.ok("a", "POST", SYNC, {"operations": [first]}))["op_status"] == {
            first["op_id"]: "synced"
        }
        if restarted:
            _restarted(w)
        other = {**first, "payload": {**first["payload"], "value": 2}}
        kind = {**first, "kind": "activity_complete"}
        # Somebody else, with the same content or not; and its own author with other content.
        for who, sent in (("nobody", first), ("nobody", other), ("a", other), ("a", kind)):
            own = _seen_there(w.field["a"])
            answer = await w.ok(who, "POST", SYNC, {"operations": [sent, own]})
            assert answer["op_status"] == {sent["op_id"]: "op_id_taken", own["op_id"]: "synced"}
            assert (answer["op_id_taken"], answer["synced"]) == (1, 1)
            assert "معرّف" in answer["reason_ar"]
        # What it is for its author: carried out once.
        answer = await w.ok("a", "POST", SYNC, {"operations": [first]})
        assert answer["op_status"] == {first["op_id"]: "synced"} and answer["op_id_taken"] == 0
        assert await _kept(w, first["op_id"]) == {(w.sub["a"], 1)}

    _run(monkeypatch, flag, case)


@FLAGS
def test_a_waiting_operation_is_not_answered_to_the_person_who_reused_its_id(monkeypatch, flag):
    """It may be carried out in that very request: its result is still not theirs."""

    async def case(w):
        await w.grant("nobody", "a")
        waiting = _seen_there(w.field["a"])
        _waiting(w, "a", waiting)
        mine = {**waiting, "payload": {**waiting["payload"], "value": 2}}
        answer = await w.ok("nobody", "POST", SYNC, {"operations": [mine]})
        assert answer["op_status"] == {waiting["op_id"]: "op_id_taken"}
        assert answer["synced"] == 1
        assert await _kept(w, waiting["op_id"]) == {(w.sub["a"], 1)}

    _run(monkeypatch, flag, case)


def test_operations_without_an_id_are_different_operations(monkeypatch):
    """The platform names each of them: no id is no common name."""

    async def case(w):
        sent = [_seen_there(w.field["a"]) for _ in range(2)]
        for number, op in enumerate(sent):
            del op["op_id"]
            op["payload"] = {**op["payload"], "observable_id": f"o-{number}", "value": number}
        answer = await w.ok("a", "POST", SYNC, {"operations": sent})
        assert list(answer["op_status"].values()) == ["synced"] * 2
        assert (answer["synced"], answer["op_id_taken"]) == (2, 0)
        kept = {value for op_id in answer["op_status"] for _, value in await _kept(w, op_id)}
        assert kept == {0, 1}

    _run(monkeypatch, None, case)


def test_an_id_taken_while_the_request_waits_is_not_answered_as_carried_out(monkeypatch):
    """Two platforms, one id: the insert waits for the other transaction and then changes nothing."""

    async def case(w):
        from api.platform_runtime import _OFFLINE_QUEUE

        sent, waiting = _seen_there(w.field["a"]), _seen_there(w.field["a"])
        take = w.admin.transaction()
        await take.start()
        await w.admin.execute(
            "INSERT INTO offline_pending_ops (op_id, tenant_id, user_id, op_kind, payload, status,"
            " created_at, processed_at) VALUES ($1::uuid, $2::uuid, $3, 'observation_create',"
            " $4::jsonb, 'processed', now(), now())",
            sent["op_id"],
            w.tenant,
            w.sub["owner"],
            json.dumps(sent["payload"]),
        )
        asked = asyncio.create_task(w.ok("a", "POST", SYNC, {"operations": [sent]}))
        while not await w.admin.fetchval(
            "SELECT EXISTS (SELECT 1 FROM pg_stat_activity a"
            " WHERE pg_backend_pid() = ANY (pg_blocking_pids(a.pid)))"
        ):
            assert not asked.done(), asked.result()
            await asyncio.sleep(0.01)
        # Meanwhile another operation came to wait in the queue; only the refused one leaves it.
        _waiting(w, "a", waiting)
        await take.commit()
        answer = await asked
        assert answer["op_status"] == {sent["op_id"]: "op_id_taken"} and answer["synced"] == 0
        assert [op.op_id for op in _OFFLINE_QUEUE.operations(w.tenant)] == [waiting["op_id"]]
        assert _OFFLINE_QUEUE._queues[w.tenant].maxlen == _OFFLINE_QUEUE.max_per_tenant
        assert await _kept(w, sent["op_id"]) == {(w.sub["owner"], 1)}
        assert answer["reason_ar"].startswith("⚠️")
        drained = await w.ok("a", "POST", SYNC, {"operations": []})
        assert drained["op_status"] == {waiting["op_id"]: "synced"}
        # The platform that lost the race still answers the one who won it.
        theirs = await w.ok("owner", "POST", SYNC, {"operations": [sent]})
        assert theirs["op_status"] == {sent["op_id"]: "synced"}
        lost = await w.ok("a", "POST", SYNC, {"operations": [sent]})
        assert lost["op_status"] == {sent["op_id"]: "op_id_taken"}
        assert lost["reason_ar"].startswith("⚠️")

    _run(monkeypatch, None, case)


@pytest.mark.parametrize(
    "value",
    [1e23, 3.4028234663852886e38, -3.4028234663852886e38, 1.7976931348623157e308, 1.0, -0.0, 0.1],
)
def test_a_number_is_the_same_after_it_was_stored(monkeypatch, value):
    """jsonb gives a large float back as an integer; the operation is its author's all the same."""

    async def case(w):
        sent = _seen_there(w.field["a"])
        sent["payload"]["value"] = value
        for _ in range(2):
            answer = await w.ok("a", "POST", SYNC, {"operations": [sent]})
            assert answer["op_status"] == {sent["op_id"]: "synced"}
        _restarted(w)
        answer = await w.ok("a", "POST", SYNC, {"operations": [sent]})
        assert answer["op_status"] == {sent["op_id"]: "synced"}
        entered = await w.ok(
            "a", "POST", "/api/v1/observations", {**_observation(w, w.field["a"]), "value": value}
        )
        answer = await w.ok("a", "POST", SYNC, {"operations": []})
        assert answer["op_status"] == {entered["op_id"]: "synced"}

    _run(monkeypatch, None, case)


def test_one_is_not_the_same_content_as_true(monkeypatch):
    async def case(w):
        sent = _seen_there(w.field["a"])
        await w.ok("a", "POST", SYNC, {"operations": [sent]})
        other = {**sent, "payload": {**sent["payload"], "value": True}}
        answer = await w.ok("a", "POST", SYNC, {"operations": [other]})
        assert answer["op_status"] == {sent["op_id"]: "op_id_taken"}
        assert (await w.ask("a", "POST", SYNC, {"operations": [sent, other]})).status_code == 400

    _run(monkeypatch, None, case)


@pytest.mark.parametrize(
    "status,answered",
    [
        ("pending", "applied"),
        ("processing", "queued"),
        ("failed", "failed"),
        ("processed", "synced"),
    ],
)
def test_after_a_restart_the_author_is_told_what_became_of_it(monkeypatch, status, answered):
    """An operation that was stored but not carried out is not called done."""

    async def case(w):
        edit = _edit(w.field["a"], "renamed")
        await w.admin.execute(
            "INSERT INTO offline_pending_ops (op_id, tenant_id, user_id, op_kind, payload, status,"
            " created_at) VALUES ($1::uuid, $2::uuid, $3, 'field.update', $4::jsonb, $5, now())",
            edit["op_id"],
            w.tenant,
            w.sub["a"],
            json.dumps(edit["payload"]),
            status,
        )
        before = (await _names(w))["a"]
        answer = await w.ok("a", "POST", SYNC, {"operations": [edit]})
        assert answer["op_status"] == {edit["op_id"]: answered}
        assert (await _names(w))["a"] == ("renamed" if answered == "applied" else before)

    _run(monkeypatch, None, case)


def test_the_journal_itself_refuses_another_operation_under_a_used_id(monkeypatch):
    async def case(w):
        from api.offline_sync_db import persist_synced_operation
        from core.offline_first import PendingOperation

        def written(who, kind, op_id):
            return PendingOperation(
                op_id=op_id,
                tenant_id=w.tenant,
                user_id=w.sub[who],
                kind=kind,
                payload={},
                created_at="2026-12-25T00:00:00Z",
            )

        op_id = str(uuid.uuid4())
        mine = written("a", "observation_create", op_id)
        for _ in range(2):
            assert await persist_synced_operation(w.admin, op=mine, tenant_id=w.tenant)
        for who, kind in (("owner", "observation_create"), ("a", "activity_complete")):
            with pytest.raises(ValueError, match="already used"):
                await persist_synced_operation(
                    w.admin, op=written(who, kind, op_id), tenant_id=w.tenant
                )

    _run(monkeypatch, None, case)


def test_an_id_of_another_tenant_is_never_a_success(monkeypatch):
    async def case(w):
        async with World(w.mp, None, w.decision_url, w.strict) as other:
            theirs = _seen_there(other.field["a"])
            await other.ok("a", "POST", SYNC, {"operations": [theirs]})
            mine = {**theirs, "payload": {**theirs["payload"], "field_id": w.field["a"]}}
            w.mp.setattr(_platform(), "_DB_POOL", w.pool)
            answer = await w.ok("a", "POST", SYNC, {"operations": [mine]})
            assert answer["op_status"] == {mine["op_id"]: "op_id_taken"}
            again = await w.ok("a", "POST", SYNC, {"operations": [mine]})
            assert (again["op_status"], again["op_id_taken"]) == (answer["op_status"], 1)
            # A day later the other tenant's queue row is cleaned up; what it synced stays.
            await w.admin.execute(
                "DELETE FROM offline_pending_ops WHERE op_id = $1::uuid", mine["op_id"]
            )
            _restarted(w)
            answer = await w.ok("a", "POST", SYNC, {"operations": [mine]})
            assert answer["op_status"] == {mine["op_id"]: "queued"} and answer["synced"] == 0
            assert await _journal(other) == {theirs["op_id"]}

    _run(monkeypatch, None, case)


def test_an_edit_sent_again_after_the_queue_was_cleaned_is_not_applied_again(monkeypatch):
    async def case(w):
        edit = _edit(w.field["a"], "first name")
        edit["payload"].pop("base_version")
        assert (await w.ok("a", "POST", SYNC, {"operations": [edit]}))["applied"] == 1
        await w.admin.execute(
            "DELETE FROM offline_pending_ops WHERE op_id = $1::uuid", edit["op_id"]
        )
        await w.admin.execute(
            "UPDATE fields SET name = 'later name' WHERE field_id = $1", w.field["a"]
        )
        _restarted(w)
        answer = await w.ok("a", "POST", SYNC, {"operations": [edit]})
        assert answer["op_status"] == {edit["op_id"]: "synced"} and answer["applied"] == 0
        assert (await _names(w))["a"] == "later name"

    _run(monkeypatch, None, case)


@pytest.mark.parametrize("row", ["processing", "pending"])
def test_what_was_carried_out_counts_over_its_unfinished_queue_row(monkeypatch, row):
    """The queue row is closed after the operation, and a failure to close it is only logged."""

    async def case(w):
        edit = _edit(w.field["a"], "first name")
        edit["payload"].pop("base_version")
        assert (await w.ok("a", "POST", SYNC, {"operations": [edit]}))["applied"] == 1
        await w.admin.execute(
            "UPDATE offline_pending_ops SET status = $2, processed_at = NULL"
            " WHERE op_id = $1::uuid",
            edit["op_id"],
            row,
        )
        await w.admin.execute(
            "UPDATE fields SET name = 'later name' WHERE field_id = $1", w.field["a"]
        )
        _restarted(w)
        answer = await w.ok("a", "POST", SYNC, {"operations": [edit]})
        assert answer["op_status"] == {edit["op_id"]: "synced"}
        assert (await _names(w))["a"] == "later name"

    _run(monkeypatch, None, case)


def test_a_repeat_beside_a_refused_id_is_not_told_as_a_plain_success(monkeypatch):
    async def case(w):
        done, used = _seen_there(w.field["a"]), _seen_there(w.field["a"])
        used["payload"]["observable_id"] = "other"  # or the second reading would replace the first
        await w.ok("a", "POST", SYNC, {"operations": [done, used]})
        other = {**used, "payload": {**used["payload"], "value": 2}}
        answer = await w.ok("a", "POST", SYNC, {"operations": [done, other]})
        assert answer["op_status"] == {done["op_id"]: "synced", used["op_id"]: "op_id_taken"}
        assert answer["reason_ar"].startswith("⚠️ عمليّات مُزامَنة")
        answer = await w.ok("a", "POST", SYNC, {"operations": [done]})
        assert answer["reason_ar"].startswith("✅")

    _run(monkeypatch, None, case)


def test_the_same_large_payload_is_not_read_number_by_number(monkeypatch):
    async def case(w):
        from api import offline_pending_db

        sent = _seen_there(w.field["a"])
        sent["payload"]["value"] = [n / 7 for n in range(2000)]

        def slow(content):
            raise AssertionError("the same text needs no reading by value")

        w.mp.setattr(offline_pending_db, "_by_value", slow)
        for _ in range(2):
            answer = await w.ok("a", "POST", SYNC, {"operations": [sent]})
            assert answer["op_status"] == {sent["op_id"]: "synced"}
            _restarted(w)

    _run(monkeypatch, None, case)


def test_an_operation_that_could_not_be_stored_waits_under_its_id(monkeypatch):
    async def case(w):
        from api import offline_pending_db

        sent = _seen_there(w.field["a"])

        async def fails(*args, **kwargs):
            raise ConnectionError("the insert was refused")

        with w.mp.context() as mp:
            mp.setattr(offline_pending_db, "enqueue_pending", fails)
            answer = await w.ok("a", "POST", SYNC, {"operations": [sent]})
            assert answer["op_status"] == {sent["op_id"]: "queued"} and answer["op_id_taken"] == 0
        answer = await w.ok("a", "POST", SYNC, {"operations": [sent]})
        assert answer["op_status"] == {sent["op_id"]: "synced"}

    _run(monkeypatch, None, case)


def test_one_id_for_two_operations_of_a_batch_takes_nothing_in(monkeypatch):
    async def case(w):
        from api.platform_runtime import _OFFLINE_QUEUE

        one = _seen_there(w.field["a"])
        two = {**one, "payload": {**one["payload"], "value": 2}}
        for other in (two, {**one, "kind": "activity_complete"}):
            sent = {"operations": [_seen_there(None), one, other]}
            assert (await w.ask("a", "POST", SYNC, sent)).status_code == 400
        assert _OFFLINE_QUEUE.operations(w.tenant) == [] and await _journal(w) == set()
        # The same operation twice is one operation.
        answer = await w.ok("a", "POST", SYNC, {"operations": [one, one]})
        assert answer["op_status"] == {one["op_id"]: "synced"} and answer["synced"] == 1

    _run(monkeypatch, None, case)


def test_while_the_used_ids_cannot_be_read_nothing_is_taken_in(monkeypatch):
    async def case(w):
        from api.platform_runtime import _OFFLINE_QUEUE
        from api.routers import sync

        async def fails(*args, **kwargs):
            raise ConnectionError("the database is away for a moment")

        w.mp.setattr(sync, "stored_operations", fails)
        answer = await w.ask("a", "POST", SYNC, {"operations": [_seen_there(w.field["a"])]})
        assert answer.status_code == 503 and _OFFLINE_QUEUE.operations(w.tenant) == []

    _run(monkeypatch, None, case)


def test_a_second_reading_that_fails_leaves_the_operations_waiting(monkeypatch):
    async def case(w):
        from api.routers import sync

        real, asked, sent = sync.stored_operations, [], _seen_there(w.field["a"])

        async def fails_once(*args):
            asked.append(args)
            if len(asked) == 2:
                raise ConnectionError("the database is away for a moment")
            return await real(*args)

        w.mp.setattr(sync, "stored_operations", fails_once)
        assert (await w.ask("a", "POST", SYNC, {"operations": [sent]})).status_code == 503
        assert await _journal(w) == set()
        answer = await w.ok("a", "POST", SYNC, {"operations": [sent]})
        assert answer["op_status"] == {sent["op_id"]: "synced"}

    _run(monkeypatch, None, case)
