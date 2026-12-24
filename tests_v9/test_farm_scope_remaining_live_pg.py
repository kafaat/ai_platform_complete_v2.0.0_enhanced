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
* the irrigation valves and schedules are still open (``routers/irrigation.py``): each case here is
  a strict expected failure, so closing one without removing its mark turns this file red.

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


# ── still open: irrigation valves and schedules ──────────────────────────────────────────────
STILL_OPEN = pytest.mark.xfail(
    strict=True,
    raises=AssertionError,
    reason="ADR-0053, not covered: routers/irrigation.py knows no farm yet",
)
VALVES = "/api/v1/irrigation/valves"
SCHEDULES = "/api/v1/irrigation/schedules"
NO_VALVE = (404, "الصمّام غير موجود")
NO_SCHEDULE = (404, "جدول الريّ غير موجود")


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
@STILL_OPEN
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


@STILL_OPEN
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


@STILL_OPEN
@pytest.mark.parametrize("what", ["valve", "schedule"])
def test_nothing_is_added_to_a_field_the_caller_may_not_write(monkeypatch, what):
    """A schedule on another farm's field is refused already (the field is looked up); a valve on
    one is not, nor anything on a field with no farm."""

    async def case(w):
        valves, _ = await _watered(w)
        path, body = {
            "valve": (VALVES, {"name": "new"}),
            "schedule": (SCHEDULES, {"name": "new", "start_time": "06:00", "duration_min": 5}),
        }[what]
        before = await _irrigation(w)
        for field, told in ((w.field["b"], 404), (w.field["none"], 403)):
            answer = await w.ask("a", "POST", path, {**body, "field_id": field})
            assert answer.status_code == told, answer.text[:300]
        if what == "schedule":
            for valve, more in (("nowhere", {}), ("b", {}), ("b", {"field_id": w.field["a"]})):
                asked = {**body, "valve_id": valves[valve], **more}
                assert _code(await w.ask("a", "POST", path, asked)) == NO_VALVE, (valve, more)
        assert await _irrigation(w) == before

    _run(monkeypatch, "on", case)


@STILL_OPEN
@pytest.mark.parametrize("path, name", [(VALVES, "valve_id"), (SCHEDULES, "schedule_id")])
def test_the_irrigation_lists_leave_out_the_other_farm(monkeypatch, path, name):
    async def case(w):
        ids = dict(zip((VALVES, SCHEDULES), await _watered(w), strict=True))[path]

        async def listed(who):
            return {row[name] for row in await w.ok(who, "GET", path)}

        assert await listed("owner") == set(ids.values())
        assert await listed("a") == {ids["a"], ids["none"]}
        assert await listed("nobody") == {ids["none"]}

    _run(monkeypatch, "on", case)


@STILL_OPEN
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
