"""ADR-0060, "The runner": what one pass does with a sealed run, decided from records alone."""

from __future__ import annotations

import contextlib
import datetime as dt
import re
import sys
from pathlib import Path
from types import SimpleNamespace

import pytest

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
    assert rt.next_run_step(run(1), seen(), now=NOW) == ("open", 2, False)
    assert rt.next_run_step(run(2), seen(), now=NOW) == ("open", 3, False)
    assert rt.next_run_step(run(3), seen(), now=NOW) == ("end", "completed", False)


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
    assert rt.next_run_step(the_run, what, now=NOW) == ("wait", None, False), why


def test_an_opening_is_measured_before_it_is_judged(rt):
    unmeasured = seen(closed=NOW - 10 * MIN, booked_m3=None)
    assert rt.next_run_step(run(), unmeasured, now=NOW).do == "measure"
    tried = {**unmeasured, "measured": True}
    assert rt.next_run_step(run(), tried, now=NOW) == ("end", "opening_not_measured", False)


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
    assert rt.next_run_step(the_run, what, now=NOW) == ("end", reason, close)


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
    level, _, text = rt._run_alert(said, "opening_not_measured", close=False)
    assert level == "warning" and "act-9" not in text and "f-7" in text
    level, _, text = rt._run_alert(said, "close_unconfirmed", close=True)
    assert level == "critical" and "act-9" in text and "close_unconfirmed" in text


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
