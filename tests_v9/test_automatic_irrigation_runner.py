"""ADR-0060, "The runner": what one pass does with a sealed run, decided from records alone."""

from __future__ import annotations

import contextlib
import datetime as dt
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import asyncpg
import pytest
from fastapi import HTTPException

PLATFORM = Path(__file__).resolve().parents[1] / "services" / "sahool-platform"
if str(PLATFORM) not in sys.path:
    sys.path.insert(0, str(PLATFORM))

from api import irrigation_closed_loop_runtime  # noqa: E402

from shared import automatic_irrigation_run as rules  # noqa: E402

pytestmark = pytest.mark.unit

NOW = dt.datetime(2026, 12, 25, 12, 0, tzinfo=dt.UTC)
SEC, MIN = dt.timedelta(seconds=1), dt.timedelta(minutes=1)
DURATION, SOAK, SHARE = 600, 900, 40.0


@pytest.fixture
def rt():
    return irrigation_closed_loop_runtime


def run(number=1, *, state="accepted", claim_age=1.0, count=3, **receipt) -> dict:
    return {
        "opening_count": count,
        "opening_duration_sec": DURATION,
        "soak_sec": SOAK,
        "openings": [
            {
                "run_opening": number,
                "state": state,
                "claimed_at": None if claim_age is None else "2026-12-25T11:00:00Z",
                "claim_age_s": claim_age,
                "receipt": receipt or None,
            }
        ],
    }


def seen(**over) -> dict:
    """An opening that was measured as signed, and has soaked, unless ``over`` says otherwise."""
    closed = over.pop("closed", NOW - SOAK * SEC)
    opened = over.pop("opened", None) or (closed or NOW) - DURATION * SEC
    return {
        "stopped": False,
        "window_end": NOW + 60 * MIN,
        "bound": True,
        "changed": None,
        "share_m3": SHARE,
        "opened_at": opened,
        "closing": {"command_id": "c", "at": closed} if closed else {"reason": "NO_CLOSE"},
        "booked_m3": SHARE,
        "measured": False,
        **over,
    }


def not_open(**over) -> dict:
    return {**seen(booked_m3=None), "opened_at": None, "closing": None, **over}


def test_the_next_opening_is_asked_once_the_last_was_measured_and_has_soaked(rt):
    assert rt.next_run_step(run(1), seen(), now=NOW)[:3] == ("open", 2, False)
    assert rt.next_run_step(run(2), seen(), now=NOW)[:3] == ("open", 3, False)
    assert rt.next_run_step(run(3), seen(), now=NOW)[:3] == ("end", "completed", False)


GRACE = rules.CLOSE_CONFIRMATION_GRACE_SEC
STILL_OPEN = {"closed": None, "booked_m3": None}


@pytest.mark.parametrize(
    "why,the_run,what",
    [
        ("queued", run(state="queued", claim_age=None), not_open()),
        ("handed out", run(state="delivering", claim_age=119), not_open()),
        ("open", run(), seen(**STILL_OPEN, opened=NOW - (DURATION + GRACE) * SEC)),
        ("meter's last reading", run(), seen(closed=NOW - 9 * MIN, booked_m3=None)),
        ("soak", run(), seen(closed=NOW - (SOAK - 1) * SEC)),
        ("receipt", run(state="delivering"), seen()),
        ("last receipt", run(3, state="delivering"), seen()),
    ],
)
def test_it_waits_for_what_is_still_on_its_way(rt, why, the_run, what):
    assert rt.next_run_step(the_run, what, now=NOW)[:3] == ("wait", None, False), why


def test_an_opening_is_measured_before_it_is_judged(rt):
    unmeasured = seen(closed=NOW - 10 * MIN, booked_m3=None)
    assert rt.next_run_step(run(), unmeasured, now=NOW).do == "measure"
    tried = {**unmeasured, "measured": True}
    assert rt.next_run_step(run(), tried, now=NOW)[:3] == ("end", "opening_not_measured", False)


@pytest.mark.parametrize(
    "the_run,what,reason,close",
    [
        (run(), seen(stopped=True), "emergency_stop", True),
        (run(3), seen(stopped=True), "emergency_stop", True),
        (run(state="queued", claim_age=None), not_open(stopped=True), "emergency_stop", True),
        (run(state="queued", claim_age=None), not_open(window_end=NOW), "window_over", False),
        (run(state="delivering", claim_age=121), not_open(), "opening_not_confirmed", True),
        (run(state="accepted", claim_age=121), not_open(), "opening_not_confirmed", True),
        (
            run(state="failed", reason="well_quota_used", nothing_sent=True),
            not_open(),
            "well_quota_used",
            False,
        ),
        (
            # Nothing was sent now, but the opening before it may still run.
            run(state="failed", reason="earlier_close_unconfirmed", nothing_sent=True),
            not_open(),
            "earlier_close_unconfirmed",
            True,
        ),
        (run(state="failed", reason="device_rejected"), not_open(), "device_rejected", True),
        (run(state="failed", reason="No: 7"), not_open(), "opening_refused", True),
        (
            run(),
            seen(**STILL_OPEN, opened=NOW - (DURATION + GRACE + 1) * SEC),
            "close_unconfirmed",
            True,
        ),
        (
            run(),
            seen(booked_m3=None, closing={"reason": "ANOTHER_OPEN_BEFORE_CLOSE"}),
            "field_valve_opened_by_another_command",
            True,
        ),
        (
            run(),
            seen(opened=NOW - (SOAK + DURATION - 31) * SEC, closed=NOW - SOAK * SEC),
            "opening_cut_short",
            False,
        ),
        (
            run(),
            seen(opened=NOW - (SOAK + DURATION + GRACE + 1) * SEC, closed=NOW - SOAK * SEC),
            "closed_late",
            False,
        ),
        (run(), seen(booked_m3=SHARE * 1.16), "opening_volume_not_as_signed", False),
        (run(), seen(booked_m3=SHARE * 0.84), "opening_volume_not_as_signed", False),
        (run(), seen(booked_m3=0.0), "opening_volume_not_as_signed", False),
        (run(3), seen(booked_m3=SHARE * 1.16), "opening_volume_not_as_signed", False),
        (run(3, state="delivering"), seen(window_end=NOW), "opening_not_confirmed", False),
        (run(), seen(bound=False), "approval_not_standing", False),
        (run(), seen(window_end=NOW + 599 * SEC), "window_over", False),
        # The soak has not passed, and once it has there is no room for another opening.
        (
            run(),
            seen(closed=NOW - (SOAK - 100) * SEC, window_end=NOW + 699 * SEC),
            "window_over",
            False,
        ),
    ],
)
def test_anything_else_ends_the_run_by_name(rt, the_run, what, reason, close):
    assert rt.next_run_step(the_run, what, now=NOW)[:3] == ("end", reason, close)


LATE = {"opened": NOW - (SOAK + DURATION + GRACE + 1) * SEC, "closed": NOW - SOAK * SEC}


def test_a_late_close_ends_the_run_before_its_volume_is_known(rt):
    step = rt.next_run_step(run(1), seen(**LATE, booked_m3=None), now=NOW)
    assert step[:3] == ("end", "closed_late", False)


@pytest.mark.parametrize(
    "m3,step",
    [
        (SHARE, ("end", "completed", False)),
        (SHARE * 1.2, ("end", "opening_volume_not_as_signed", False)),
        (None, ("measure", None, False)),
    ],
)
def test_the_last_opening_is_judged_by_its_volume_however_late_it_closed(rt, m3, step):
    assert rt.next_run_step(run(3), seen(**LATE, booked_m3=m3), now=NOW)[:3] == step


RAIN = {"changed": "field_rained_since"}
OPEN_NOW = {**STILL_OPEN, "opened": NOW - 5 * MIN, **RAIN}
EARLY = {"closed": NOW - 20 * MIN, "opened": NOW - 24 * MIN, **RAIN}


@pytest.mark.parametrize(
    "why,the_run,what,step",
    [
        ("queued", run(state="queued", claim_age=None), not_open(**RAIN), "cancelled"),
        ("handed out", run(state="delivering", claim_age=119), not_open(**RAIN), "close"),
        ("open", run(), seen(**OPEN_NOW), "close"),
        ("the last one, open", run(3), seen(**OPEN_NOW), "close"),
        ("closed by it, not yet metered", run(), seen(**EARLY, booked_m3=None), "measure"),
        ("closed by it", run(), seen(**EARLY, booked_m3=16.0), "end"),
        ("the last one, closed by it", run(3), seen(**EARLY, booked_m3=16.0), "end"),
        ("closed by it, no meter", run(), seen(**EARLY, booked_m3=None, measured=True), "end"),
        ("soaking", run(), seen(closed=NOW - 11 * MIN, **RAIN), "end"),
        ("over before it", run(3), seen(**RAIN), "completed"),
    ],
)
def test_rain_or_a_newer_decision_stops_what_is_left(rt, why, the_run, what, step):
    """What may be open is closed and measured first; a dose that was all given stays complete."""
    expected = {
        "cancelled": ("end", "field_rained_since", True, False),
        "close": ("close", None, False, True),
        "measure": ("measure", None, False, True),
        "end": ("end", "field_rained_since", False, True),
        "completed": ("end", "completed", False, True),
    }[step]
    assert rt.next_run_step(the_run, what, now=NOW) == expected, why


@pytest.mark.parametrize(
    "refused,changed,reason",
    [
        ("superseded_by_close", "field_rained_since", "field_rained_since"),
        ("duration_exceeds_plan_window", "newer_decision_for_field", "newer_decision_for_field"),
        ("superseded_by_close", None, "superseded_by_close"),
        # What the valve or the well said is told, whatever the weather.
        ("well_quota_used", "field_rained_since", "well_quota_used"),
    ],
)
def test_an_opening_the_close_overtook_is_told_as_what_closed_it(rt, refused, changed, reason):
    for nothing_sent in (True, False):
        failed = run(state="failed", reason=refused, nothing_sent=nothing_sent)
        step = rt.next_run_step(failed, not_open(changed=changed), now=NOW)
        assert step == ("end", reason, not nothing_sent, True)


WAS_AND_IS = (("queued", None), ("delivering", 1.0))


def test_rain_does_not_hide_a_worse_reason(rt):
    late = seen(**STILL_OPEN, **RAIN, opened=NOW - (DURATION + GRACE + 1) * SEC)
    assert rt.next_run_step(run(), late, now=NOW)[:3] == ("end", "close_unconfirmed", True)
    unanswered = run(state="delivering", claim_age=121)
    step = rt.next_run_step(unanswered, not_open(**RAIN), now=NOW)
    assert step == ("end", "opening_not_confirmed", True, True)
    stopped = rt.next_run_step(run(), seen(stopped=True, **RAIN), now=NOW)
    assert stopped == ("end", "emergency_stop", True, True)


async def test_the_owner_is_asked_for_two_hundred_live_runs(monkeypatch):
    from api import decision_service_client as client

    asked = []

    async def get(path, *, tenant_id, params):
        asked.append((path, params))
        return {"authoritative": True, "tenant_id": tenant_id, "items": []}

    monkeypatch.setattr(client, "decision_get_json", get)
    assert await client.list_live_automatic_runs(tenant_id="a") == []
    assert asked == [("/v1/automatic-runs/live", {"limit": 200})]


@pytest.mark.parametrize(
    "said", [{"authoritative": False}, {"tenant_id": "b"}, {"tenant_id": None}]
)
async def test_a_list_that_is_not_the_tenants_own_is_not_followed(monkeypatch, said):
    from api import decision_service_client as client

    async def get(*_a, **_k):
        return {"authoritative": True, "tenant_id": "a", "items": [LIVE], **said}

    monkeypatch.setattr(client, "decision_get_json", get)
    with pytest.raises(HTTPException) as refused:
        await client.list_live_automatic_runs(tenant_id="a")
    assert refused.value.status_code == 503


@pytest.mark.parametrize(
    "early,step", [(0, ("open", 2)), (30, ("open", 2)), (31, ("end", "opening_cut_short"))]
)
def test_a_valve_whose_own_timer_runs_a_little_fast_was_not_cut_short(rt, early, step):
    closed = NOW - SOAK * SEC
    timed = seen(closed=closed, opened=closed - (DURATION - early) * SEC)
    assert rt.next_run_step(run(), timed, now=NOW)[:2] == step


def test_the_room_left_is_enough_when_the_opening_just_fits(rt):
    fits = seen(window_end=NOW + 600 * SEC)
    assert rt.next_run_step(run(), fits, now=NOW).do == "open"
    for share in (0.85, 1.15):
        measured = seen(booked_m3=SHARE * share)
        assert rt.next_run_step(run(), measured, now=NOW).do == "open", share


def test_a_run_that_is_complete_does_not_need_its_approval_any_more(rt):
    assert rt.next_run_step(run(3), seen(bound=False), now=NOW).what == "completed"


def test_every_reason_is_one_the_owner_of_the_run_accepts(rt):
    """decision-service refuses an end whose reason is not a name of this form."""
    source = Path(rt.__file__).read_text(encoding="utf-8")
    runner = source[source.index("class RunStep") :]
    names = set(re.findall(r'RunStep\(\s*"end", "([^"]+)"', runner))
    assert len(names) >= 10, names
    assert all(re.fullmatch(r"[a-z][a-z0-9_]{2,63}", name) for name in names), names


@pytest.mark.parametrize(
    "runner,settlement,registered",
    [("0", "true", []), ("1", "false", []), ("1", "true", [("automatic_irrigation_runner", 30.0)])],
)
def test_it_is_registered_only_when_its_runs_can_be_settled(
    rt, monkeypatch, runner, settlement, registered
):
    monkeypatch.setenv(rules.RUNNER_FLAG, runner)
    monkeypatch.setenv(rules.FLAG, "1")
    monkeypatch.setenv("AUTOMATIC_IRRIGATION_SETTLEMENT_ENABLED", settlement)
    jobs = []

    class Scheduler:
        def register(self, name, interval, _job):
            jobs.append((name, interval))

    def claim(job, **_kw):
        return job

    done = rt.register_runner_task(Scheduler(), claim, pool_getter=lambda: None)
    assert (done, jobs) == (bool(registered), registered)


def test_the_warning_says_whether_to_go_and_look_at_the_valve(rt):
    said = {**run(2), "field_id": "f-7", "actuator_device_id": "act-9"}
    level, _, text = rt._run_alert(said, "opening_not_measured", look=False)
    assert level == "warning" and "act-9" not in text and "f-7" in text
    level, _, text = rt._run_alert(said, "close_unconfirmed", look=True)
    assert level == "critical" and "act-9" in text and "close_unconfirmed" in text


@pytest.mark.parametrize("where", ["command", "payload", None])
def test_what_the_runner_asks_for_is_the_same_at_every_pass_and_names_the_zone(rt, where):
    """The key is the run's and the opening's: a repeated pass is a replay, not a second opening."""
    first = {"command": "open", "payload": {}}
    if where:
        (first if where == "command" else first["payload"])["zone_id"] = "z-1"
    live = {**LIVE, "openings": [{**LIVE["openings"][0], "command_payload": first}]}
    asked = [rt._run_request(live, "open", key="2", number=2) for _ in range(2)]
    closing = [rt._run_request(live, "close", key="close") for _ in range(2)]
    assert asked[0] == asked[1] and closing[0] == closing[1]
    assert asked[0]["idempotency_key"] != closing[0]["idempotency_key"]
    for request in (asked[0], closing[0]):
        assert request["command_payload"].get("zone_id") == ("z-1" if where else None)


async def test_the_runners_close_cannot_carry_a_command_that_opens(monkeypatch):
    from api import decision_service_client, irrigation_automatic_reservation

    asked = []

    async def owner(*args, **_kw):
        asked.append(args)
        return {}

    monkeypatch.setattr(decision_service_client, "create_execution_request", owner)
    run = {"dispatch_authorization_id": "auth-1"}
    user = SimpleNamespace(tenant_id="t", user_id="u")
    for command, sent in (("open", 0), ("close", 1)):
        request = {"command_payload": {"command": command, "payload": {}}}
        with contextlib.suppress(ValueError):
            await irrigation_automatic_reservation.ask_to_close_a_run(request, run=run, user=user)
        assert len(asked) == sent


# ── what one pass does with an answer that is late, lost or no ─────────────────────────────
USER = SimpleNamespace(tenant_id="t", user_id="system-scheduler")
LIVE = {
    **run(1),
    "dispatch_authorization_id": "auth-1",
    "execution_plan_id": "plan-1",
    "decision_id": "d-1",
    "field_id": "f-1",
    "actuator_device_id": "act-1",
}
LIVE["openings"][0]["command_payload"] = {"command": "open", "payload": {}}


@pytest.fixture
def starts(monkeypatch):
    """What a person sends to start a sealed run; ``asked``: what reached decision-service."""
    from api import decision_service_client, irrigation_automatic_reservation

    for flag in (rules.FLAG, rules.RUNNER_FLAG):
        monkeypatch.setenv(flag, "1")
    monkeypatch.setenv("AUTOMATIC_IRRIGATION_RESERVATION_ENABLED", "false")
    world = SimpleNamespace(asked=[])

    async def owner(*args, **_kw):
        world.asked.append(args)
        return {"status": "ok"}

    async def start(**inner):
        payload = {"execution_plan_id": "plan-1", "duration_sec": DURATION, **inner}
        return await irrigation_automatic_reservation.execute_dispatch_authorization(
            "auth-1",
            {
                "execution_plan_id": "plan-1",
                "operation_type": rules.OPERATION,
                "target_type": "equipment",
                "target_id": "act-1",
                "command_payload": {"command": "open", "payload": payload},
            },
            user=USER,
        )

    monkeypatch.setattr(decision_service_client, "create_execution_request", owner)
    world.start = start
    return world


@pytest.mark.parametrize("number", [True, 1.0, "1", None, 0, 2])
async def test_a_run_starts_with_the_number_one_and_nothing_that_only_equals_it(starts, number):
    with pytest.raises(HTTPException) as refused:
        await starts.start(run_opening=number)
    assert refused.value.status_code == 409
    assert (refused.value.detail, starts.asked) == (
        "automatic_run_starts_with_its_first_opening",
        [],
    )


@pytest.mark.parametrize(
    "fault", [asyncpg.PostgresError("x"), asyncpg.InterfaceError("x"), OSError(), TimeoutError()]
)
async def test_no_run_starts_while_the_fields_water_cannot_be_read(starts, monkeypatch, fault):
    from api import irrigation_automatic_reservation

    async def unreadable(*_a, **_k):
        raise fault

    monkeypatch.setattr(irrigation_automatic_reservation, "_begin_run", unreadable)
    with pytest.raises(HTTPException) as refused:
        await starts.start()
    assert (refused.value.status_code, refused.value.detail) == (503, "field_water_unavailable")
    assert starts.asked == []


@pytest.fixture
def pass_(rt, monkeypatch):
    """``advance_automatic_run`` with its neighbours replaced; ``did`` is what it asked of them."""
    from api import decision_service_client, irrigation_automatic_reservation

    world = SimpleNamespace(did=[], sees=seen(), open=None, close=None, asked=NOW, reads=[LIVE])

    def neighbour(name, answer=lambda: None):
        async def asked(*args, **_kw):
            world.did.append((name, args[1] if name == "end" else None))
            if name == "alert":
                world.told = args[2]
            if (refusal := answer()) is not None:
                raise refusal
            return {"status": "ok", "requested_at": world.asked.isoformat()}

        return asked

    async def state(*_a, **_k):
        """``reads``: what the owner says at each reading; the last one stands."""
        return {"automatic_run": world.reads.pop(0) if len(world.reads) > 1 else world.reads[0]}

    async def sees(*_a, **_k):
        return world.sees

    monkeypatch.setattr(rt, "_read_plan_state", state)
    monkeypatch.setattr(rt, "_see_run", sees)
    monkeypatch.setattr(rt, "_alert_run_stopped", neighbour("alert"))
    monkeypatch.setattr(decision_service_client, "end_automatic_run", neighbour("end"))
    for name, attr in (("open", "ask_for_next_opening"), ("close", "ask_to_close_a_run")):
        monkeypatch.setattr(
            irrigation_automatic_reservation,
            attr,
            neighbour(name, lambda n=name: getattr(world, n)),
        )
    world.run = lambda: rt.advance_automatic_run(USER, LIVE, now=NOW)
    return world


def _refusal(status, reason="no"):
    from api.irrigation_automatic_reservation import AutomaticReservationRefused

    return AutomaticReservationRefused(reason, status)


@pytest.mark.parametrize(
    "answer",
    [
        HTTPException(502, "the answer was lost"),
        HTTPException(503, "down"),
        HTTPException(409, "automatic_run_soak_not_over"),
        HTTPException(409, "automatic_run_opening_before_not_confirmed"),
        _refusal(503, "AQUIFER_RESERVATION_UNAVAILABLE"),
    ],
    ids=lambda exc: str(getattr(exc, "detail", exc)),
)
async def test_an_opening_that_may_still_be_given_does_not_end_the_run(pass_, answer):
    pass_.open = answer
    with pytest.raises(type(answer)):
        await pass_.run()
    assert pass_.did == [("open", None)]


@pytest.mark.parametrize(
    "answer,reason",
    [
        (HTTPException(409, "automatic_run_was_closed"), "automatic_run_was_closed"),
        (_refusal(409, "AQUIFER_LAST_RUN_VOLUME_NOT_BOOKED"), "aquifer_last_run_volume_not_booked"),
    ],
)
async def test_an_opening_that_is_refused_for_good_ends_the_run(pass_, answer, reason):
    pass_.open = answer
    assert await pass_.run() == {"outcome": "ended", "reason": reason}
    assert pass_.did == [("open", None), ("alert", None), ("end", reason)]


@pytest.mark.parametrize(
    "asked,refusal,told",
    [
        (NOW - GRACE * SEC, None, False),
        (NOW - (GRACE + 1) * SEC, None, True),
        (NOW, HTTPException(409, "automatic_run_window_over"), True),
        (NOW, HTTPException(503, "down"), False),
    ],
    ids=["within its time", "not confirmed in time", "refused for good", "ask again"],
)
async def test_a_valve_that_does_not_confirm_the_close_is_told_to_people_at_once(
    pass_, asked, refusal, told
):
    """Counted from the CLOSE, not from the end of an opening that may be half an hour long."""
    pass_.sees, pass_.asked, pass_.close = seen(**OPEN_NOW), asked, refusal
    again = refusal is not None and refusal.status_code == 503
    with pytest.raises(HTTPException) if again else contextlib.nullcontext():
        assert (await pass_.run())["outcome"] == "waiting", (
            "it is still followed to its measurement"
        )
    assert pass_.did == [("close", None), *([("alert", None)] if told else [])]
    if told:
        assert (pass_.told.what, pass_.told.close, pass_.told.look) == (RAIN["changed"], True, True)


async def test_an_opening_handed_out_while_it_was_being_cancelled_is_followed(pass_):
    waiting, taken = ({**LIVE, **run(state=s, claim_age=a)} for s, a in WAS_AND_IS)
    for one in (waiting, taken):
        one["openings"][0]["command_payload"] = {"command": "open", "payload": {}}
    pass_.sees, pass_.reads = not_open(**RAIN), [waiting, taken]
    assert await pass_.run() == {"outcome": "waiting", "close": "asked"}
    assert pass_.did == [("close", None)], "neither ended nor called finished: it may be open"
    pass_.did.clear()
    pass_.reads = [waiting]
    assert (await pass_.run())["outcome"] == "ended"
    assert pass_.did == [("close", None), ("alert", None), ("end", RAIN["changed"])]


@pytest.mark.parametrize("status,ends", [(409, True), (422, True), (429, False), (503, False)])
async def test_a_close_that_nobody_will_take_does_not_keep_the_run(pass_, status, ends):
    pass_.sees, pass_.close = seen(stopped=True), HTTPException(status, "no")
    with contextlib.nullcontext() if ends else pytest.raises(HTTPException):
        assert (await pass_.run())["close"] == "refused:no"
    said = [("close", None), ("alert", None)]
    assert pass_.did == said + [("end", "emergency_stop")] * ends


async def test_a_run_that_was_ended_meanwhile_is_left_alone(pass_, rt, monkeypatch):
    async def ended(*_a, **_k):
        return {"automatic_run": {**LIVE, "ended_at": "2026-12-25T11:59:00Z"}}

    monkeypatch.setattr(rt, "_read_plan_state", ended)
    assert (await pass_.run(), pass_.did) == ({"outcome": "waiting"}, [])


@pytest.fixture
def tenants(rt, monkeypatch):
    """Two tenants with three runs each, every run a second of work on a clock of our own."""
    from api import decision_service_client, scheduler

    world = SimpleNamespace(clock=0.0, looked=[], broken=set(), names=["a", "b"])

    async def named(_pool, *, sweep):
        return world.names

    async def live(*, tenant_id):
        if tenant_id in world.broken:
            raise HTTPException(503, "down")
        return [
            {"dispatch_authorization_id": f"{tenant_id}{n}", "field_id": "f", "age_s": 1.0}
            for n in range(3)
        ]

    async def advance(_user, run, *, now=None):
        world.clock += 1
        world.looked.append(run["dispatch_authorization_id"])
        return {"outcome": "waiting"}

    monkeypatch.setattr(scheduler, "list_sweep_tenant_ids", named)
    monkeypatch.setattr(decision_service_client, "list_live_automatic_runs", live)
    monkeypatch.setattr(rt, "advance_automatic_run", advance)
    monkeypatch.setattr(rt, "time", SimpleNamespace(monotonic=lambda: world.clock))
    monkeypatch.setattr(rt, "_FIRST_RUN_TENANT", 0)
    monkeypatch.setattr(rt, "_NEXT_RUN", {})
    return world


async def test_one_tenants_failure_does_not_stop_the_others(rt, tenants):
    tenants.broken = {"a"}
    counts = await rt.run_live_automatic_runs(None)
    assert tenants.looked == ["b0", "b1", "b2"]
    assert (counts["failed"], counts["waiting"]) == (1, 3)


async def test_a_pass_that_runs_out_of_time_stops_and_every_run_gets_its_turn(
    rt, tenants, monkeypatch
):
    monkeypatch.setattr(rt, "RUNNER_PASS_SECONDS", 2)
    counts = await rt.run_live_automatic_runs(None)
    assert tenants.looked == ["a0", "a1"] and counts["deferred"] == 2, "one run and one tenant"
    for _ in range(3):
        await rt.run_live_automatic_runs(None)
    assert tenants.looked == ["a0", "a1", "b0", "b1", "a2", "a0", "b2", "b0"]


async def test_the_next_pass_begins_with_the_tenants_the_last_one_left_out(
    rt, tenants, monkeypatch
):
    monkeypatch.setattr(rt, "RUNNER_PASS_SECONDS", 4)
    tenants.names = ["a", "b", "c", "d"]
    for _ in range(2):
        await rt.run_live_automatic_runs(None)
    assert tenants.looked == ["a0", "a1", "a2", "b0", "c0", "c1", "c2", "d0"]
