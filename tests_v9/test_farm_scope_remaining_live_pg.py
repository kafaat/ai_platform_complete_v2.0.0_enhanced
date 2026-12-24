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

from tests_v9.test_farm_scope_decisions_live_pg import (  # noqa: F401
    ADMIN_DSN,
    DSN,
    NO_FARM,
    World,
    _code,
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
                if key in seen or not flag:
                    assert answer.status_code == 200, (who, key)
                else:
                    assert _code(answer) == NO_REC, (who, key)
        assert _code(await w.ask("a", "GET", f"{RECS}/no-such")) == NO_REC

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

    _run(monkeypatch, "on", case, decisions)


@pytest.mark.parametrize("strict", [False, True], ids=["platform-stores", "service-stores"])
def test_with_the_flag_off_any_manager_records_an_outcome(monkeypatch, decisions, strict):
    async def case(w):
        stored = await _recommended(w)
        for key in w.field:
            body = _outcome(w.field[key], stored[key])
            assert (await w.ask("nobody", "POST", f"{RECS}/outcomes", body)).status_code == 201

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
                async with asyncio.timeout(10):  # until the recorder waits for this transaction
                    while not await w.admin.fetchval(
                        "SELECT EXISTS (SELECT 1 FROM pg_stat_activity a"
                        " WHERE pg_backend_pid() = ANY (pg_blocking_pids(a.pid)))"
                    ):
                        assert not sent.done(), sent.result().text
                        await asyncio.sleep(0.01)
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
        "issued_by": str(uuid.uuid4()),
        "reviewed_by": str(uuid.uuid4()),
    }


@FLAGS
def test_a_systems_certificate_follows_its_fields_farm(monkeypatch, flag):
    async def case(w):
        async with Commissioning(w) as c:

            async def issue(who, key, system, version):
                body = _certificate(w, w.field.get(key, f"gone-{w.tag}"), system, version)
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

    _run(monkeypatch, flag, case)
