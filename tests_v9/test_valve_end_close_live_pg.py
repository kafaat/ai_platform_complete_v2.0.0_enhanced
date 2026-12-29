"""ADR-0048, addendum 4 — the service's own CLOSE at the end of an opening, on a live PostgreSQL.

The real service code, the real queue, log, registry and kill switch, as the restricted role
(NOSUPERUSER NOBYPASSRLS). Only the MQTT edge is simulated: ``_Valve`` decides with the
repository's reference of the firmware's check (``cmd_signing_v2.reference_apply``) and answers
with the signed acknowledgement of the device. Openings last one second, so the ends are real.

What this cannot show: anything about water or a real relay. An acknowledgement stands for the
relay command. Physical behaviour is NOT VERIFIED.
"""

from __future__ import annotations

import asyncio
import contextlib
import json
import logging
import os
import sys
import time
import uuid
from datetime import UTC, datetime, timedelta
from types import SimpleNamespace

import pytest

pytestmark = [pytest.mark.integration, pytest.mark.security]

# Read before any import: on the certifying CI step a missing dependency fails the run.
_CERTIFICATION_REQUIRED = os.getenv("VALVE_END_CLOSE_CERTIFICATION_REQUIRED") == "1"
if _CERTIFICATION_REQUIRED:
    os.environ["ACTUATOR_OPEN_DURATION_CERTIFICATION_REQUIRED"] = "1"  # the shared harness

import test_actuator_open_duration_live_pg as harness  # noqa: E402
from test_actuator_open_duration_live_pg import (  # noqa: E402, F401 — fixtures by name
    dispatch,
    line,
    manual,
    process,
    runtime,
    silenced,
    unreachable,
    world,
)

pytestmark += harness.pytestmark[2:]  # the same skip without the two databases

_admin, _item, _seen = harness._admin, harness._item, harness._seen
_Broker, _Down, _NoAnswer = harness._Broker, harness._Down, harness._NoAnswer
WINDOW = 30.0  # OPEN_PUBLISH_WINDOW_SEC


async def _log(tenant: str) -> list[dict]:
    """The tenant's rows, oldest first, with every delivery column."""
    conn = await harness.asyncpg.connect(harness._ADMIN_DSN)
    try:
        rows = await conn.fetch(
            "SELECT * FROM device_commands_log WHERE tenant_id = $1::uuid ORDER BY sent_at", tenant
        )
    finally:
        await conn.close()
    return [{**dict(r), "payload": json.loads(r["payload"] or "{}")} for r in rows]


async def _ends(tenant: str) -> list[dict]:
    return [r for r in await _log(tenant) if r["triggered_by"] == "open_end"]


async def _until(condition, *, seconds: float = 8.0) -> float:
    """Wait until ``condition()`` (may be a coroutine function) holds; the time it took."""
    start = time.monotonic()
    while time.monotonic() - start < seconds:
        got = condition()
        if asyncio.iscoroutine(got):
            got = await got
        if got:
            return time.monotonic() - start
        await asyncio.sleep(0.02)
    raise AssertionError("it did not happen in time")


class _Valve:
    """One device: the firmware's check, its counter, its open timer and its signed answer."""

    def __init__(self, tenant: str, field: str, device: str, *services) -> None:
        cs = services[0].cs
        self.cs, self.tenant, self.device, self.services = cs, tenant, device, services
        self.state = cs.DeviceState(
            tenant, device, field, cs.derive_device_key(harness.MASTER, tenant, device)
        )
        self.online, self.acks, self.lose_acks = True, True, 0
        #: (command, id, verdict, monotonic time, ctr)
        self.got: list[tuple[str, str, str, float, int]] = []

    async def receive(self, message: dict) -> None:
        if not self.online:
            return
        verdict = self.cs.reference_apply(
            self.state, message, time_synced=False, now_ms=time.time_ns() // 1_000_000
        )
        self.got.append((message["cmd"], message["id"], verdict, time.monotonic(), message["ctr"]))
        if not self.acks:
            return
        if self.lose_acks > 0 and message["cmd"] == "CLOSE":
            self.lose_acks -= 1
            return
        result = "applied" if verdict == self.cs.ACCEPT else "rejected"
        await asyncio.sleep(0.05)
        for service in self.services:
            with contextlib.suppress(Exception):  # the listener logs it and goes on
                await harness._ack(service, self.tenant, self.device, message["id"], result)

    def commands(self, verdict: str | None = None) -> list[str]:
        return [g[0] for g in self.got if verdict in (None, g[2])]

    def at(self, command: str) -> float:
        return next(g[3] for g in self.got if g[0] == command and g[2] == self.cs.ACCEPT)


_valves: dict[str, _Valve] = {}
_deliveries: set[asyncio.Task] = set()


class _Edge(_Broker):
    """The broker with devices behind it. A device's answer takes a path of its own."""

    async def publish(self, topic, message, qos=0):
        await super().publish(topic, message, qos)
        valve = _valves.get(topic.split("/")[2])
        if valve is not None:
            task = asyncio.create_task(valve.receive(json.loads(message)))
            _deliveries.add(task)
            task.add_done_callback(_deliveries.discard)


class _EdgeWithoutPuback(_Edge):
    """The device gets the message; the broker's confirmation does not arrive."""

    async def publish(self, topic, message, qos=0):
        await super().publish(topic, message, qos)
        raise TimeoutError("no PUBACK")


def _configure(service, monkeypatch, tenant: str) -> None:
    monkeypatch.setattr(service, "ACTUATOR_MODE", "real")
    monkeypatch.setattr(service, "ACTUATOR_IDEMPOTENCY_MODE", "local")
    monkeypatch.setattr(service, "FEATURE_AUTOMATION_RULES_ACTUATION", "true")
    monkeypatch.setattr(service, "MQTTClient", _Edge)
    monkeypatch.setattr(service, "FEATURE_ACTUATOR_END_CLOSE", "true", raising=False)
    monkeypatch.setattr(service, "ACTUATOR_END_CLOSE_TENANT_IDS", tenant, raising=False)
    for name, seconds in (
        ("_END_CLOSE_TICK_SEC", 0.02),
        ("_END_CLOSE_RETRY_SEC", 0.4),
        ("_END_CLOSE_SLOW_RETRY_SEC", 0.4),
        ("_END_CLOSE_DB_WAIT_SEC", 0.4),
        ("_OPENINGS_INTERVAL_SEC", 0.1),
        ("_UNCONFIRMED_INTERVAL_SEC", 0.1),
    ):
        monkeypatch.setattr(service, name, seconds, raising=False)


@pytest.fixture
async def replica(process, world, monkeypatch):  # noqa: F811
    """``await replica()``: another process of the service, set up as ``service`` is."""

    async def start():
        module = await process()
        _configure(module, monkeypatch, world[0])
        return module

    return start


@pytest.fixture
async def service(runtime, world, monkeypatch):  # noqa: F811
    """The service with the feature on and one valve on the edge; loops not started."""
    tenant, field, device = world
    _configure(runtime, monkeypatch, tenant)
    await _seen(tenant, device)
    _valves.clear()
    _valves[device] = _Valve(tenant, field, device, runtime)
    yield runtime
    for task in list(_deliveries):
        task.cancel()
    _valves.clear()


@pytest.fixture
def valve(service, world) -> _Valve:  # noqa: F811
    return _valves[world[2]]


@pytest.fixture
async def running():
    """``running(service)``: start its two loops; returns a function that stops them (a crash)."""
    tasks = []

    def start(*services):
        mine = [
            asyncio.create_task(loop())
            for service in services
            for loop in (service.end_close_loop, service.openings_loop)
        ]
        tasks.extend(mine)

        async def crash() -> None:
            for task in mine:
                task.cancel()
            await asyncio.gather(*mine, return_exceptions=True)

        return crash

    yield start
    for task in tasks:
        task.cancel()
    await asyncio.gather(*tasks, return_exceptions=True)


def _now_item(device: str, command: str, payload: dict, *, ago: float = 0.0) -> dict:
    at = datetime.now(UTC) - timedelta(seconds=ago)
    return _item(device, command, payload, requested_at=at.isoformat())


@pytest.fixture
def open_by(service, world, manual, dispatch):  # noqa: F811
    """``await open_by(origin, seconds)``: one OPEN through a real command path."""
    tenant, field, device = world

    async def go(origin: str = "manual", seconds: float = 1) -> None:
        if origin == "manual":
            await manual(tenant, device, "open_valve", {"duration_sec": seconds})
        elif origin == "rules":
            await harness._add_rule(tenant, field, device, "open_valve", {"duration_sec": seconds})
            await service.evaluate_rules("soil_moisture", 42.0, tenant, field)
        elif origin == "compensation":
            prior = {"device": device, "command": "close", "payload": {"duration_sec": seconds}}
            await service._compensate([prior], tenant, "other", "start", field_id=field)
        else:
            await dispatch(tenant, _now_item(device, "open_valve", {"duration_sec": seconds}))

    return go


async def _open_row(service, tenant: str, device: str, seconds: float, state: str) -> str:
    """An OPEN on record in ``state``, sent by a process that is gone. Nothing on the wire."""
    if state == "queued":
        return await harness._queue(service, tenant, device, "open", {"duration_sec": seconds})
    cid = await harness._publish(service, tenant, device, "open", {"duration_sec": seconds})
    if state == "device_acked":
        assert (await harness._ack(service, tenant, device, cid)).accepted
    elif state != "published":
        await _admin(
            "UPDATE device_commands_log SET delivery_state = $2, expired_at = now() "
            "WHERE command_id = $1",
            cid,
            state,
        )
    return cid


# ══ A. the CLOSE at the end ══════════════════════════════════════════════════
@pytest.mark.parametrize("origin", ["manual", "rules", "dispatch", "compensation"])
async def test_every_opening_is_closed_at_its_acknowledgement_plus_its_duration(
    service, world, valve, open_by, running, origin
):
    tenant, _field, device = world
    running(service)
    await open_by(origin)
    acknowledged = await _until(lambda: _acked(tenant, "open")) and time.monotonic()
    await _until(lambda: _acked(tenant, "close"))
    late = valve.at("CLOSE") - valve.at("OPEN") - 1.0
    assert 0.0 <= late < 0.8, f"CLOSE {late:.2f} s after the end"
    assert acknowledged
    await asyncio.sleep(0.6)  # more than one repeat interval
    assert valve.commands() == ["OPEN", "CLOSE"], "nothing is repeated after the acknowledgement"
    [opened, closed] = await _log(tenant)
    assert closed["payload"] == {
        "reason": "end_of_opening",
        "ends_command_id": opened["command_id"],
    }
    assert (closed["triggered_by"], closed["command"]) == ("open_end", "close")
    # What the platform's settlement pairs an OPEN with: an acknowledged CLOSE, queued after the
    # OPEN's publish and acknowledged after the OPEN's own acknowledgement.
    assert closed["queued_at"] >= opened["published_at"]
    assert closed["device_acked_at"] - opened["device_acked_at"] >= timedelta(seconds=1)
    assert service._openings == {}


async def _acked(tenant: str, direction: str) -> bool:
    return any(
        r["delivery_state"] == "device_acked" and r["command"].startswith(direction)
        for r in await _log(tenant)
    )


async def test_nothing_is_sent_while_the_flag_is_off(
    service, world, valve, open_by, running, monkeypatch
):
    monkeypatch.setattr(service, "FEATURE_ACTUATOR_END_CLOSE", None)
    await open_by("manual")
    assert service._openings == {}, "nothing is remembered"
    started = await _started_by_lifespan(service, monkeypatch)
    assert not {"end_close_loop", "openings_loop"} & started
    monkeypatch.setattr(service, "FEATURE_ACTUATOR_END_CLOSE", "true")
    assert {"end_close_loop", "openings_loop"} <= await _started_by_lifespan(service, monkeypatch)
    monkeypatch.setattr(service, "ACTUATOR_MODE", "disabled")
    assert not {"end_close_loop", "openings_loop"} & await _started_by_lifespan(
        service, monkeypatch
    )


async def _started_by_lifespan(service, monkeypatch) -> set[str]:
    """The names of the background tasks the real lifespan starts."""
    monkeypatch.setattr(service, "DATABASE_URL", "")
    monkeypatch.setattr(service, "mqtt_sensor_listener", lambda: asyncio.sleep(0))
    monkeypatch.setattr(service, "mqtt_ack_listener", lambda: asyncio.sleep(0))
    pool, before = service._pool, asyncio.all_tasks()
    monkeypatch.setattr(service, "_pool", None)
    async with service.lifespan(SimpleNamespace(state=SimpleNamespace())):
        new = asyncio.all_tasks() - before
        names = {t.get_coro().__name__ for t in new}
        for task in new:
            task.cancel()
        await asyncio.gather(*new, return_exceptions=True)
    monkeypatch.setattr(service, "_pool", pool)
    return names


async def test_an_opening_without_an_acknowledgement_ends_by_its_publish(
    service, world, valve, open_by, running
):
    tenant, _field, _device = world
    valve.acks = False
    running(service)
    start = time.monotonic()
    await open_by("manual")
    await _until(lambda: "CLOSE" in valve.commands())
    assert 1.0 <= valve.at("CLOSE") - start < 1.8
    [opened, closed] = await _log(tenant)
    assert opened["device_acked_at"] is None and closed["triggered_by"] == "open_end"


async def test_an_open_whose_publish_is_unknown_ends_at_the_latest_moment_it_could_have_run(
    service, world, valve, open_by, running, monkeypatch
):
    """The broker's confirmation was lost and the device's answer too. It could have been handed
    over until the end of the publish window, so the end counts from there."""
    tenant, _field, _device = world
    valve.acks = False
    monkeypatch.setattr(service, "MQTTClient", _EdgeWithoutPuback)
    await open_by("manual", 2)
    monkeypatch.setattr(service, "MQTTClient", _Edge)
    [opened] = await _log(tenant)
    assert opened["delivery_state"] == "queued"
    running(service)
    await harness._age(tenant, opened["command_id"], WINDOW)  # 2 s are left
    await asyncio.sleep(1.2)
    assert valve.commands() == ["OPEN"], "still inside the time it may be running"
    await _until(lambda: "CLOSE" in valve.commands())


@pytest.mark.parametrize("reason", ["not_handed_to_broker", "device_rejected"])
async def test_an_open_that_never_opened_gets_no_close(
    service, world, valve, open_by, running, monkeypatch, reason
):
    tenant, _field, device = world
    running(service)
    if reason == "not_handed_to_broker":
        monkeypatch.setattr(service, "MQTTClient", _Down)
        await open_by("manual")
        monkeypatch.setattr(service, "MQTTClient", _Edge)
    else:
        valve.online = False
        await open_by("manual")
        [opened] = await _log(tenant)
        ack = await harness._ack(service, tenant, device, opened["command_id"], "unknown_command")
        assert ack.target == "device_rejected"
        valve.online = True
    await asyncio.sleep(1.8)
    assert valve.commands() == [] and await _ends(tenant) == []


async def test_the_close_is_repeated_until_the_device_acknowledges_one(
    service, world, valve, open_by, running
):
    """Lost acknowledgements: the same row and id, with a growing counter, so that the device runs
    the repeat again and answers it as applied."""
    tenant, _field, _device = world
    valve.lose_acks = 2
    running(service)
    await open_by("manual")
    await _until(lambda: _acked(tenant, "close"))
    closes = [g for g in valve.got if g[0] == "CLOSE"]
    assert len(closes) == 3 and len({g[1] for g in closes}) == 1
    assert [g[2] for g in closes].count(valve.cs.ACCEPT) >= 2
    [row] = await _ends(tenant)
    assert row["delivery_state"] == "device_acked"


async def test_a_device_that_was_offline_past_the_ack_deadline_is_closed_under_a_new_row(
    service, world, valve, open_by, running
):
    tenant, _field, _device = world
    running(service)
    await open_by("manual")
    await _until(lambda: _acked(tenant, "open"))
    valve.online = False
    await _until(lambda: _has_ends(tenant, 1))
    first = (await _ends(tenant))[0]["command_id"]
    await _admin(
        "UPDATE device_commands_log SET ack_deadline = now() - interval '1 s', "
        "queued_at = queued_at - interval '2 s' WHERE command_id = $1",
        first,
    )
    await _until(lambda: _has_ends(tenant, 2))
    valve.online = True
    await _until(lambda: _acked(tenant, "close"))
    states = {r["command_id"]: r["delivery_state"] for r in await _ends(tenant)}
    assert len(states) == 2 and states[first] != "device_acked"


async def _has_ends(tenant: str, count: int) -> bool:
    return len(await _ends(tenant)) >= count


@pytest.mark.parametrize("broker", [_Down, _NoAnswer])
async def test_the_close_goes_out_as_soon_as_the_broker_is_back(
    service, world, valve, open_by, running, monkeypatch, broker
):
    """While the broker is away one row waits; it does not end as ``publish_failed``."""
    tenant, _field, _device = world
    running(service)
    await open_by("manual")
    await _until(lambda: _acked(tenant, "open"))
    monkeypatch.setattr(service, "MQTTClient", broker)
    await asyncio.sleep(2.0)
    assert "CLOSE" not in valve.commands()
    monkeypatch.setattr(service, "MQTTClient", _Edge)
    await _until(lambda: _acked(tenant, "close"))
    assert len(await _ends(tenant)) == 1


async def test_a_valve_someone_closed_with_an_acknowledgement_gets_no_second_close(
    service,
    world,
    valve,
    open_by,
    running,
    manual,  # noqa: F811
):
    tenant, _field, device = world
    running(service)
    await open_by("manual")
    await _until(lambda: _acked(tenant, "open"))
    await manual(tenant, device, "close_valve")
    await _until(lambda: _acked(tenant, "close"))
    await asyncio.sleep(1.5)
    assert valve.commands() == ["OPEN", "CLOSE"]
    [person] = [r for r in await _log(tenant) if r["command"] == "close_valve"]
    assert person["triggered_by"] != "open_end", "a person's CLOSE stays their own"


async def test_a_persons_close_without_an_acknowledgement_does_not_spare_the_end_close(
    service,
    world,
    valve,
    open_by,
    running,
    manual,  # noqa: F811
):
    tenant, _field, device = world
    running(service)
    await open_by("manual")
    await _until(lambda: _acked(tenant, "open"))
    valve.lose_acks = 1
    await manual(tenant, device, "close_valve")
    await _until(lambda: _has_ends(tenant, 1))
    await _until(lambda: _acked(tenant, "close"))


async def test_a_newer_opening_is_not_closed_at_the_end_of_the_older_one(
    service,
    world,
    valve,
    open_by,
    running,
    manual,  # noqa: F811
):
    tenant, _field, device = world
    running(service)
    await open_by("manual", 2)
    await _until(lambda: _acked(tenant, "open"))
    await manual(tenant, device, "close_valve")
    await _until(lambda: _acked(tenant, "close"))
    await open_by("manual", 3)
    second = time.monotonic()
    await asyncio.sleep(2.3)  # the first would have ended by now
    assert valve.commands() == ["OPEN", "CLOSE", "OPEN"]
    await _until(lambda: len(valve.got) == 4)
    assert valve.got[-1][0] == "CLOSE" and 2.9 <= valve.got[-1][3] - second < 3.9
    [end] = await _ends(tenant)
    assert end["payload"]["ends_command_id"] == valve.got[2][1]


async def test_a_newer_opening_of_another_replica_is_the_only_one_ended(
    service, world, valve, open_by, running, replica
):
    """This process still remembers the first OPEN; only the database knows of the second."""
    tenant, _field, device = world
    await open_by("manual", 1)
    await _until(lambda: _acked(tenant, "open"))
    await asyncio.sleep(
        1.1
    )  # over; nobody confirmed its end, so the next OPEN needs a person's word
    await harness._said_closed(service, tenant, device)
    newer = await _open_row(await replica(), tenant, device, 1, "published")
    assert len(service._openings) == 1
    running(service)
    await _until(lambda: _acked(tenant, "close"))
    await asyncio.sleep(0.6)
    assert [r["payload"]["ends_command_id"] for r in await _ends(tenant)] == [newer]


async def test_a_close_the_device_ran_before_the_open_does_not_count_as_its_end(
    service, world, valve, running
):
    """The CLOSE was sent second and acknowledged first: the OPEN ran after it."""
    tenant, _field, device = world
    cid = await _open_row(service, tenant, device, 1, "published")
    closed = await harness._publish(service, tenant, device, "close_valve", {})
    assert (await harness._ack(service, tenant, device, closed)).accepted
    [row] = await service._read_openings(tenant)
    assert row["closed"], "without an answer to the OPEN it counts"
    assert (await harness._ack(service, tenant, device, cid)).accepted
    [row] = await service._read_openings(tenant)
    assert not row["closed"]
    running(service)
    await _until(lambda: _has_ends(tenant, 1))


async def test_the_end_close_neither_refuses_nor_ends_an_opening_requested_before_it(
    service,
    world,
    valve,
    running,
    dispatch,  # noqa: F811
):
    """Two openings approved one after the other. The second was requested before the first one's
    end CLOSE. Neither the service (``_closed_since``) nor the device (its counter) may refuse it,
    and a copy of that CLOSE arriving late must not shut the second opening."""
    tenant, _field, device = world
    first = _now_item(device, "open_valve", {"duration_sec": 1}, ago=2)
    second = _now_item(device, "open_valve", {"duration_sec": 5}, ago=1)
    running(service)
    await dispatch(tenant, first)
    await _until(lambda: _acked(tenant, "close"))
    seen = await dispatch(tenant, second)
    assert seen.receipts[-1]["receipt_status"] == "accepted", seen.receipts
    await _until(lambda: len(valve.got) == 3)
    assert valve.commands(valve.cs.ACCEPT) == ["OPEN", "CLOSE", "OPEN"], valve.got
    late = next(json.loads(m) for _t, m in _Broker.published if json.loads(m)["cmd"] == "CLOSE")
    await valve.receive(late)
    assert valve.got[-1][2] == valve.cs.REJ_REPLAY


async def test_a_close_the_device_keeps_refusing_is_numbered_above_everything(
    service, world, valve, open_by, running, monkeypatch
):
    """The device ran something numbered higher (a clock ahead, another issuer). In doubt, close."""
    tenant, _field, _device = world
    monkeypatch.setattr(service, "_END_CLOSE_FAST_SEC", 0.6)
    await open_by("manual")
    await _until(lambda: _acked(tenant, "open"))
    valve.state.last_ctr += 1_200_000  # 1.2 s ahead
    running(service)
    await _until(lambda: _acked(tenant, "close"))
    verdicts = [g[2] for g in valve.got if g[0] == "CLOSE"]
    assert verdicts[0] == valve.cs.REJ_REPLAY and verdicts[-1] == valve.cs.ACCEPT


# ── restart, replicas, tenants ──
@pytest.mark.parametrize("state", ["queued", "published", "device_acked", "expired"])
@pytest.mark.parametrize("left", [0.8, -5.0])
async def test_a_restart_ends_the_openings_of_the_process_before_it(
    service, world, valve, replica, running, state, left
):
    """Each state an OPEN can be found in, before its end and after it."""
    tenant, _field, device = world
    cid = await _open_row(service, tenant, device, 600, state)
    unknown = WINDOW if state == "queued" else 0.0
    await harness._age(tenant, cid, 600 + unknown - left)
    fresh = await replica()
    valve.services = (fresh,)
    assert service._openings and not fresh._openings
    running(fresh)
    took = await _until(lambda: _acked(tenant, "close"))
    assert took >= left - 0.3
    [end] = await _ends(tenant)
    assert end["payload"]["ends_command_id"] == cid and valve.commands() == ["CLOSE"]


@pytest.mark.parametrize("state", ["queued", "published", "expired", "publish_failed"])
async def test_a_restart_goes_on_with_the_close_of_the_process_before_it(
    service, world, valve, replica, running, open_by, monkeypatch, state
):
    """It crashed after the CLOSE row was written, after its publish, or long before."""
    tenant, _field, device = world
    crash = running(service)
    await open_by("manual")
    await _until(lambda: _acked(tenant, "open"))
    monkeypatch.setattr(service, "MQTTClient", _Down)
    await _until(lambda: _has_ends(tenant, 1))
    await crash()
    await asyncio.sleep(0.1)
    [end] = await _ends(tenant)
    await _admin(
        "UPDATE device_commands_log SET delivery_state = $2, "
        "published_at = CASE WHEN $2 = 'published' THEN now() END, "
        "expired_at = CASE WHEN $2 = 'expired' THEN now() END WHERE command_id = $1",
        end["command_id"],
        state,
    )
    fresh = await replica()
    valve.services = (fresh,)
    running(fresh)
    await _until(lambda: _acked(tenant, "close"))
    ends = await _ends(tenant)
    assert len(ends) == (1 if state in ("queued", "published") else 2)
    assert ends[0]["command_id"] == end["command_id"]


async def test_after_a_restart_only_listed_tenants_are_covered_and_the_log_says_so(
    service, world, valve, replica, running, open_by, monkeypatch, caplog
):
    tenant, _field, device = world
    monkeypatch.setattr(service, "ACTUATOR_END_CLOSE_TENANT_IDS", "")
    with caplog.at_level(logging.WARNING):
        await open_by("manual")
    assert "is not in ACTUATOR_END_CLOSE_TENANT_IDS" in caplog.text
    crash = running(service)
    await _until(lambda: _acked(tenant, "close"))  # this process sent the OPEN and ends it
    await crash()
    await _admin("DELETE FROM device_commands_log WHERE tenant_id = $1::uuid", tenant)
    await _open_row(service, tenant, device, 1, "published")
    fresh = await replica()
    monkeypatch.setattr(fresh, "ACTUATOR_END_CLOSE_TENANT_IDS", str(uuid.uuid4()))
    running(fresh)
    await asyncio.sleep(1.8)
    assert await _ends(tenant) == []


async def test_two_replicas_share_one_close(service, world, valve, replica, running, open_by):
    tenant, _field, _device = world
    other = await replica()
    valve.services = (service, other)
    running(service, other)
    await open_by("manual")
    await _until(lambda: _acked(tenant, "close"))
    await asyncio.sleep(1.0)
    [end] = await _ends(tenant)
    ids = {g[1] for g in valve.got if g[0] == "CLOSE"}
    assert ids == {end["command_id"]} and valve.commands().count("CLOSE") <= 2
    assert service._openings == {} == other._openings


async def test_a_tenant_never_ends_the_opening_of_another(service, world, valve, replica, running):
    """The same device id under another tenant's name reads no row and sends nothing."""
    tenant, _field, device = world
    await _open_row(service, tenant, device, 1, "published")
    service._openings.clear()
    stranger = str(uuid.uuid4())
    assert len(await service._read_openings(tenant)) == 1
    assert await service._read_openings(stranger) == []
    assert await service._read_openings(stranger, device_id=device) == []
    fresh = await replica()
    fresh.ACTUATOR_END_CLOSE_TENANT_IDS = stranger
    running(fresh)
    await asyncio.sleep(1.6)
    assert _Broker.published == []


# ── nothing holds it up ──
@pytest.mark.parametrize("kind", ["established", "new"])
async def test_the_database_going_silent_does_not_delay_the_close(
    service,
    world,
    valve,
    line,
    silenced,
    open_by,
    running,
    kind,  # noqa: F811
):
    tenant, _field, _device = world
    await open_by("manual")
    await _until(lambda: _acked(tenant, "open"))
    await silenced(kind)
    valve.lose_acks = 1  # the answer to the unrecorded CLOSE finds no database anyway
    running(service)
    await _until(lambda: "CLOSE" in valve.commands())
    assert valve.at("CLOSE") - valve.at("OPEN") < 1.0 + 0.4 + 0.5, "one wait for the database"
    assert await _ends(tenant) == []
    line.heal()
    await _until(lambda: _acked(tenant, "close"), seconds=15)
    [end] = await _ends(tenant)
    assert {g[1] for g in valve.got if g[0] == "CLOSE"} == {end["command_id"]}


async def test_another_tenants_request_does_not_hold_the_end_close_of_a_silent_database(
    service,
    world,
    valve,
    silenced,
    open_by,
    running,  # noqa: F811
):
    """An opening noted without its field: the CLOSE takes it from the last registry read."""
    tenant, _field, device = world
    await open_by("manual")
    await _until(lambda: _acked(tenant, "open"))
    assert await service._registry_device(str(uuid.uuid4()), device) is None
    for opening in service._openings.values():
        opening.field_id = None
    await silenced("established")
    running(service)
    await _until(lambda: "CLOSE" in valve.commands(valve.cs.ACCEPT))


async def test_a_stuck_device_does_not_delay_the_close_of_another(
    service, world, valve, open_by, running, monkeypatch
):
    tenant, field, device = world
    stuck = "valve-stuck-" + uuid.uuid4().hex[:6]
    await _admin(
        "INSERT INTO iot_devices (device_id, tenant_id, name, type, field_id, status) "
        "VALUES ($1, $2::uuid, $1, 'actuator', $3, 'online')",
        stuck,
        tenant,
        field,
    )

    class Hanging(_Edge):
        async def publish(self, topic, message, qos=0):
            if stuck in topic:
                await asyncio.sleep(3600)
            await super().publish(topic, message, qos)

    try:
        await _open_row(service, tenant, stuck, 1, "published")
        monkeypatch.setattr(service, "MQTTClient", Hanging)
        running(service)
        await open_by("manual")
        await _until(lambda: _acked(tenant, "close"))
        assert valve.at("CLOSE") - valve.at("OPEN") < 1.8
    finally:
        await _admin("DELETE FROM iot_devices WHERE device_id = $1", stuck)


async def test_an_engaged_switch_does_not_hold_the_end_close(
    service, world, valve, open_by, running
):
    tenant, _field, _device = world
    await open_by("manual")
    await _until(lambda: _acked(tenant, "open"))
    await harness._halt(tenant)
    running(service)
    await _until(lambda: _acked(tenant, "close"))


async def test_simulation_stays_simulated(service, world, valve, open_by, running, monkeypatch):
    tenant, _field, _device = world
    monkeypatch.setattr(service, "ACTUATOR_MODE", "simulation")
    running(service)
    await open_by("manual")
    await _until(lambda: _has_ends(tenant, 1))
    await asyncio.sleep(1.0)
    assert [r["delivery_state"] for r in await _log(tenant)] == ["simulated", "simulated"]
    assert _Broker.published == [] and service._openings == {}
    await service._find_unconfirmed(tenant)
    assert service._unconfirmed[tenant] == {}


# ══ B. a CLOSE nobody confirmed ══════════════════════════════════════════════
def _gauge(service, name: str) -> float | None:
    """The metric's value; ``None`` if the service does not report it."""
    for sample in service.end_close_metrics_text().splitlines():
        if sample.startswith(f"sahool_actuator_{name} "):
            return float(sample.split()[1])
    return None


async def test_an_unconfirmed_close_is_counted_logged_and_listed_until_it_is_confirmed(
    service, world, valve, open_by, running, caplog
):
    tenant, _field, device = world
    route = harness.importlib.import_module("routers.commands")
    metrics = harness.importlib.import_module("routers.metrics")
    claims = {**harness.CLAIMS, "tenant_id": tenant}
    crash = running(service)
    await open_by("manual")
    await _until(lambda: _acked(tenant, "open"))
    valve.online = False
    await _until(lambda: _has_ends(tenant, 1))
    await asyncio.sleep(0.4)
    assert _gauge(service, "unconfirmed_closes") == 0, "a minute's grace"
    [opened, *_] = await _log(tenant)
    with caplog.at_level(logging.INFO):
        await harness._age(tenant, opened["command_id"], 70)
        await _until(lambda: _gauge(service, "unconfirmed_closes") == 1)
        await asyncio.sleep(0.4)
        lines = [r.getMessage() for r in caplog.records if "UNCONFIRMED CLOSE" in r.getMessage()]
        assert len(lines) == 1, "said once"
        assert device in lines[0] and "Whether the valve is closed is not known" in lines[0]
        answer = await route.list_unconfirmed_closes(claims=claims)
        [item] = answer["unconfirmed"]
        assert (item["device_id"], item["opening_command_id"]) == (device, opened["command_id"])
        assert item["end_closes_recorded"] >= 1 and answer["valve_position"] == "not_verified"
        stranger = await route.list_unconfirmed_closes(
            claims={**claims, "tenant_id": str(uuid.uuid4())}
        )
        assert stranger["unconfirmed"] == []
        valve.online = True
        await _until(lambda: _gauge(service, "unconfirmed_closes") == 0)
    assert (await route.list_unconfirmed_closes(claims=claims))["unconfirmed"] == []
    text = (await metrics.prometheus_metrics()).body.decode()
    assert "sahool_actuator_end_close_enabled 1" in text
    assert tenant not in text and device not in text
    await crash()


async def test_it_is_repeated_for_its_time_and_stays_counted_after_that(
    service, world, valve, open_by, running, monkeypatch, caplog
):
    tenant, _field, device = world
    monkeypatch.setattr(service, "_UNCONFIRMED_GRACE_SEC", 0.3)
    monkeypatch.setattr(service, "_END_CLOSE_GIVE_UP_SEC", 1.0)
    running(service)
    valve.online = False
    await open_by("manual")
    [opened] = await _log(tenant)
    with caplog.at_level(logging.ERROR):
        await _until(lambda: _gauge(service, "end_closes_given_up_total") == 1)
    assert "Check the valve on site" in caplog.text
    assert len(_Broker.published) >= 3, "the OPEN and more than one CLOSE"
    await asyncio.sleep(0.3)
    sent = len(_Broker.published)
    await asyncio.sleep(1.0)
    assert len(_Broker.published) == sent and service._openings == {}
    assert _gauge(service, "unconfirmed_closes") == 1
    await harness._age(tenant, opened["command_id"], 5 * 86400)
    await asyncio.sleep(0.4)
    assert _gauge(service, "unconfirmed_closes") == 1, "age alone does not clear it"
    assert (await _listed(tenant))[0]["opening_command_id"] == opened["command_id"]


async def _listed(tenant: str) -> list[dict]:
    route = harness.importlib.import_module("routers.commands")
    answer = await route.list_unconfirmed_closes(claims={**harness.CLAIMS, "tenant_id": tenant})
    return answer["unconfirmed"]


@pytest.mark.parametrize("ago", [3700, 5 * 3600, 6 * 86400])
async def test_an_opening_that_ended_while_the_service_was_down_is_counted_and_closed(
    service, world, valve, replica, running, monkeypatch, ago
):
    """Nobody ended it and no CLOSE is on record. A new process says so and sends the CLOSE."""
    tenant, _field, device = world
    cid = await _open_row(service, tenant, device, 600, "device_acked")
    await harness._age(tenant, cid, 600 + ago)
    valve.online = False
    fresh = await replica()
    valve.services = (fresh,)
    said = []  # a new process sets up logging anew, which ends caplog's
    monkeypatch.setattr(fresh.logger, "error", lambda text, *args: said.append(text % args))
    running(fresh)
    await _until(lambda: _gauge(fresh, "unconfirmed_closes") == 1)
    await _until(lambda: _has_ends(tenant, 1))
    await _until(lambda: said)
    assert said[0].startswith(f"UNCONFIRMED CLOSE tenant={tenant} device={device} opening={cid}")
    [item] = await _listed(tenant)
    assert item["opening_command_id"] == cid and item["raises_alarm"] is True
    valve.online = True
    await _until(lambda: _acked(tenant, "close"))
    await _until(lambda: _gauge(fresh, "unconfirmed_closes") == 0)
    assert {r["payload"]["ends_command_id"] for r in await _ends(tenant)} == {cid}


async def test_a_late_close_does_not_refuse_an_opening_that_waited_out_the_outage(
    service,
    world,
    valve,
    replica,
    running,
    dispatch,  # noqa: F811
):
    """Approved during the outage and sent after it. The late CLOSE belongs to the first opening."""
    tenant, _field, device = world
    await dispatch(tenant, _now_item(device, "open_valve", {"duration_sec": 60}, ago=7200))
    await _until(lambda: _acked(tenant, "open"))
    [opened] = await _log(tenant)
    await harness._age(tenant, opened["command_id"], 7200)
    crash = running(service)
    await _until(lambda: _acked(tenant, "close"))
    await crash()
    await dispatch(tenant, _now_item(device, "open_valve", {"duration_sec": 60}, ago=1800))
    await _until(lambda: len(valve.got) >= 3)
    assert valve.commands(valve.cs.ACCEPT) == ["OPEN", "CLOSE", "OPEN"], valve.got


async def test_an_outage_of_the_database_for_the_whole_time_is_counted_too(
    service,
    world,
    valve,
    line,
    silenced,
    open_by,
    running,  # noqa: F811
    monkeypatch,
):
    """The device answers, but no answer can be recorded. Memory counts until the database can."""
    tenant, _field, _device = world
    monkeypatch.setattr(service, "_UNCONFIRMED_GRACE_SEC", 0.3)
    monkeypatch.setattr(service, "_END_CLOSE_GIVE_UP_SEC", 1.5)
    crash = running(service)
    await open_by("manual")
    await _until(lambda: _acked(tenant, "open"))
    await _until(lambda: service._openings_read_at)
    await silenced("established")
    await _until(lambda: _gauge(service, "unconfirmed_closes") == 1)
    assert _gauge(service, "end_closes_given_up_total") == 0, "it does not wait for the giving up"
    await _until(lambda: _gauge(service, "end_closes_given_up_total") == 1)
    assert service._openings == {} and _gauge(service, "unconfirmed_closes") == 1
    # The device ran a CLOSE nobody could record, so it refuses the next one: two tries are needed.
    monkeypatch.setattr(service, "_END_CLOSE_GIVE_UP_SEC", 60.0)
    line.heal()
    await _until(lambda: _acked(tenant, "close"), seconds=15)
    await _until(lambda: _gauge(service, "unconfirmed_closes") == 0)
    await crash()


async def test_openings_from_before_the_feature_raise_no_alarm_but_can_be_listed(
    service, world, running, monkeypatch
):
    """What tells them apart is how they were recorded, not their age."""
    tenant, _field, device = world
    monkeypatch.setattr(service, "FEATURE_ACTUATOR_END_CLOSE", None)
    cid = await _open_row(service, tenant, device, 60, "device_acked")
    monkeypatch.setattr(service, "FEATURE_ACTUATOR_END_CLOSE", "true")
    await harness._age(tenant, cid, 7200)
    running(service)
    await _until(lambda: service._openings_read_at)
    await asyncio.sleep(0.4)
    assert _gauge(service, "unconfirmed_closes") == 0
    assert _Broker.published == [] and await _ends(tenant) == []
    [item] = await _listed(tenant)
    assert item["opening_command_id"] == cid and item["raises_alarm"] is False


async def test_an_opening_from_before_the_feature_that_it_tried_to_end_stays_counted(
    service, world, valve, running, monkeypatch
):
    tenant, _field, device = world
    monkeypatch.setattr(service, "FEATURE_ACTUATOR_END_CLOSE", None)
    cid = await _open_row(service, tenant, device, 1, "published")
    monkeypatch.setattr(service, "FEATURE_ACTUATOR_END_CLOSE", "true")
    valve.online = False
    crash = running(service)
    await _until(lambda: _has_ends(tenant, 1))
    await crash()
    await harness._age(tenant, cid, 7200)
    service._openings.clear()  # what the next process knows
    await service._find_unconfirmed(tenant)
    assert _gauge(service, "unconfirmed_closes") == 1


async def test_an_opening_from_before_the_feature_does_not_hide_a_later_one(
    service, world, monkeypatch
):
    """The same valve, both over for more than an hour and tried by nobody. The older one raises no
    alarm and has waited longer; the later one was queued with the feature on and must raise it."""
    tenant, _field, device = world
    monkeypatch.setattr(service, "FEATURE_ACTUATOR_END_CLOSE", None)
    before = await _open_row(service, tenant, device, 60, "published")
    monkeypatch.setattr(service, "FEATURE_ACTUATOR_END_CLOSE", "true")
    await harness._age(tenant, before, 9000)
    later = await _open_row(service, tenant, device, 60, "published")
    await harness._age(tenant, later, 7200)
    service._openings.clear()  # only the database knows
    await service._find_unconfirmed(tenant)
    assert _gauge(service, "unconfirmed_closes") == 1
    listed = {item["opening_command_id"]: item["raises_alarm"] for item in await _listed(tenant)}
    assert listed == {before: False, later: True}


async def test_a_process_that_has_not_looked_yet_reports_no_number(
    service, world, running, monkeypatch
):
    """A zero would clear the alert of the process before it."""
    assert _gauge(service, "unconfirmed_closes") is None
    running(service)
    await _until(lambda: _gauge(service, "unconfirmed_closes") == 0)
    service._unconfirmed.clear()
    monkeypatch.setattr(service, "FEATURE_ACTUATOR_END_CLOSE", None)
    assert _gauge(service, "unconfirmed_closes") == 0, "switched off: nobody looks"


@pytest.mark.parametrize("answers", [False, True])
async def test_a_newer_opening_does_not_clear_the_alarm_its_confirmed_close_does(
    service, world, answers
):
    """Pulses: each ends less than a minute before the next. Only an acknowledged CLOSE is an answer
    here; a person's word lets the next one start and leaves the alarm on."""
    tenant, _field, device = world
    first = await _open_row(service, tenant, device, 60, "published")
    await harness._age(tenant, first, 200)
    for ago in (130, 70, 0):  # ended 70 s ago, ended 10 s ago, running
        seen = await harness._said_closed(service, tenant, device)
        pulse = await _open_row(
            service, tenant, device, 60, "device_acked" if answers else "published"
        )
        await harness._age(tenant, seen, ago)
        await harness._age(tenant, pulse, ago)
        await service._find_unconfirmed(tenant)
        assert _gauge(service, "unconfirmed_closes") == 1
        [item] = await _listed(tenant)
        assert item["opening_command_id"] == first, "the one that has been waiting longest"
    closed = await harness._publish(service, tenant, device, "close_valve", {})
    await service._find_unconfirmed(tenant)
    assert _gauge(service, "unconfirmed_closes") == 1, "published is not acknowledged"
    assert (await harness._ack(service, tenant, device, closed)).accepted
    await service._find_unconfirmed(tenant)
    assert _gauge(service, "unconfirmed_closes") == 0 and await _listed(tenant) == []


async def test_a_week_of_unanswered_pulses_is_read_within_one_database_step(service, world):
    """Five silent valves pulsed every three minutes: 33 000 rows. ``_db`` cuts it after 5 s."""
    tenant, _field, _device = world
    await _admin(
        """INSERT INTO device_commands_log
             (tenant_id, device_id, command, payload, status, triggered_by, command_id,
              delivery_state, queued_at, ack_deadline, sent_at)
           SELECT $1::text::uuid, 'v' || d, CASE WHEN k = 0 THEN 'open_valve' ELSE 'close' END,
                  CASE WHEN k = 0 THEN jsonb_build_object('duration_sec', 120)
                       ELSE jsonb_build_object('ends_command_id', $1::text || d || '_' || g) END,
                  'sent', CASE WHEN k = 0 THEN 'rule' ELSE 'open_end' END,
                  CASE WHEN k = 0 THEN '' ELSE 'end_' END || $1::text || d || '_' || g,
                  'queued', at, at + interval '1 min', at
             FROM generate_series(1, 5) d, generate_series(1, 3300) g, generate_series(0, 1) k,
                  LATERAL (SELECT now() - g * interval '3 min' + k * interval '2 min' AS at) t""",
        tenant,
    )
    found = await _listed(tenant)
    assert [item["device_id"] for item in found] == [f"v{n}" for n in range(1, 6)]
    assert {item["opening_command_id"].rpartition("_")[2] for item in found} == {"3300"}
    assert all(item["raises_alarm"] and item["end_closes_recorded"] == 1 for item in found)


async def test_a_close_acknowledged_before_the_open_was_does_not_clear_the_alarm(service, world):
    """The CLOSE was sent second and ran first."""
    tenant, _field, device = world
    cid = await _open_row(service, tenant, device, 60, "published")
    closed = await harness._publish(service, tenant, device, "close_valve", {})
    assert (await harness._ack(service, tenant, device, closed)).accepted
    assert (await harness._ack(service, tenant, device, cid)).accepted
    for command_id in (cid, closed):
        await harness._age(tenant, command_id, 200)
    assert [i["opening_command_id"] for i in await _listed(tenant)] == [cid]


async def test_the_list_answers_503_while_the_database_is_down(
    service,
    world,
    unreachable,
    monkeypatch,  # noqa: F811
):
    monkeypatch.setattr(service, "_pool", unreachable)
    with pytest.raises(harness.importlib.import_module("fastapi").HTTPException) as refused:
        await _listed(world[0])
    assert refused.value.status_code == 503


# ── the counter and the time, without the database's help ──
def _ctrs(command: str) -> list[int]:
    wire = [json.loads(m) for _t, m in _Broker.published]
    return [m["ctr"] for m in wire if m["cmd"] == command]


async def test_two_openings_requested_in_the_same_millisecond_both_run(
    service,
    world,
    valve,
    running,
    dispatch,  # noqa: F811
):
    """Their counters differ only in the slot below the millisecond; the CLOSE goes in between."""
    tenant, _field, device = world
    at = (datetime.now(UTC) - timedelta(seconds=5)).isoformat()

    def item(slots: range, seconds: int) -> tuple[dict, int]:
        while True:
            found = _item(device, "open_valve", {"duration_sec": seconds}, requested_at=at)
            slot = service.cs.stable_counter(at, found["execution_request_id"]) % 1000
            if slot in slots:
                return found, slot

    first, slot = item(range(800), 1)
    second, _ = item(range(slot + 20, slot + 120), 5)
    crash = running(service)
    await dispatch(tenant, first)
    await _until(lambda: _acked(tenant, "close"))
    await crash()
    await dispatch(tenant, second)
    await _until(lambda: len(valve.got) == 3)
    assert valve.commands(valve.cs.ACCEPT) == ["OPEN", "CLOSE", "OPEN"], valve.got


async def test_a_close_sent_while_the_database_is_silent_keeps_its_place(
    service,
    world,
    valve,
    line,
    silenced,
    running,
    dispatch,  # noqa: F811
    monkeypatch,
):
    """Nobody can tell whether it is still wanted. Even refused and repeated for long, it must not
    be numbered above an opening requested since."""
    tenant, _field, device = world
    monkeypatch.setattr(service, "_END_CLOSE_FAST_SEC", 0.5)
    await dispatch(tenant, _now_item(device, "open_valve", {"duration_sec": 1}, ago=600))
    await _until(lambda: _acked(tenant, "open"))
    [opening] = service._openings.values()
    await silenced("established")
    opening.refused = True
    crash = running(service)
    await _until(lambda: len(_ctrs("CLOSE")) >= 3)
    await crash()
    [opened], closes = _ctrs("OPEN"), _ctrs("CLOSE")
    assert closes == sorted(set(closes)) and opened < closes[0]
    assert closes[-1] < opened + 1000 * 1000, "within a second of the OPEN, not at the present"


async def test_the_end_moves_with_an_acknowledgement_only_the_database_knows(
    service, world, valve, open_by, running, replica
):
    """Another replica took the acknowledgement. The CLOSE here must not come before the end."""
    tenant, _field, device = world
    other = await replica()
    valve.acks = False
    await open_by("manual", 1)
    [opened] = await _log(tenant)
    await asyncio.sleep(0.8)
    assert (await harness._ack(other, tenant, device, opened["command_id"])).accepted
    acknowledged = time.monotonic()
    task = asyncio.create_task(service.end_close_loop())
    try:
        await _until(lambda: "CLOSE" in valve.commands())
    finally:
        task.cancel()
    assert valve.at("CLOSE") - acknowledged >= 0.95


async def test_a_lost_confirmation_does_not_count_as_sent_now(service, valve, open_by, monkeypatch):
    """This process's own memory: the OPEN may still go out until the end of its window."""
    valve.acks = False
    monkeypatch.setattr(service, "MQTTClient", _EdgeWithoutPuback)
    await open_by("manual", 1)
    monkeypatch.setattr(service, "MQTTClient", _Edge)
    [opening] = service._openings.values()
    left = opening.ends - asyncio.get_running_loop().time()
    assert WINDOW - 2 < left <= WINDOW + 1


async def test_an_acknowledgement_waits_for_the_publish_to_be_recorded(service, world):
    """A quick device: its answer must not replace the time at which the OPEN was sent."""
    tenant, _field, device = world
    payload = {"duration_sec": 60}
    cid = await harness._queue(service, tenant, device, "open", payload)
    answer = asyncio.create_task(harness._ack(service, tenant, device, cid))
    await asyncio.sleep(0.3)
    await service.log_command(
        None, device, "open", payload, "sent", tenant, command_id=cid, delivery_state="published"
    )
    assert (await answer).accepted
    [row] = await _log(tenant)
    assert row["published_at"] - row["sent_at"] >= timedelta(seconds=0.25)


async def test_the_age_of_the_last_look_grows_while_the_database_gives_no_answer(
    service,
    world,
    line,
    silenced,
    running,  # noqa: F811
):
    running(service)
    await _until(lambda: service._openings_read_at)
    await silenced("established")
    await asyncio.sleep(1.5)
    assert _gauge(service, "openings_read_age_seconds") > 1.0
    line.heal()
    await _until(lambda: _gauge(service, "openings_read_age_seconds") < 1.0)


# ══ C1. a kill switch engaged while the OPEN is on its way ═══════════════════
def _engaging(tenant: str, *, scope: str = "tenant", field=None, device=None):
    """The switch is engaged while the client of the first command connects to the broker."""
    done = []

    class Engaging(_Edge):
        async def __aenter__(self):
            if not done:
                done.append(1)
                await _admin(
                    "INSERT INTO actuation_killswitch (tenant_id, scope, field_id, valve_id, "
                    "reason) VALUES ($1::uuid, $2, $3, $4, 'drill')",
                    tenant,
                    scope,
                    field,
                    device,
                )
            return self

    return Engaging


@pytest.mark.parametrize("origin", ["manual", "rules", "dispatch", "compensation"])
@pytest.mark.parametrize("scope", ["tenant", "field", "valve"])
async def test_a_switch_engaged_during_the_broker_connect_closes_the_valve_at_once(
    service, world, valve, open_by, monkeypatch, origin, scope
):
    tenant, field, device = world
    monkeypatch.setattr(
        service,
        "MQTTClient",
        _engaging(
            tenant,
            scope=scope,
            field=field if scope == "field" else None,
            device=device if scope == "valve" else None,
        ),
    )
    await open_by(origin, 600)
    if origin == "dispatch":
        assert valve.commands() == []
        [row] = await _log(tenant)
        assert (row["delivery_state"], row["delivery_reason"]) == (
            "publish_failed",
            "not_handed_to_broker",
        )
        return
    await _until(lambda: _acked(tenant, "close"))
    assert valve.commands(valve.cs.ACCEPT) == ["OPEN", "CLOSE"]


async def test_the_manual_answer_says_that_the_valve_was_closed_again(
    service,
    world,
    valve,
    manual,  # noqa: F811
    monkeypatch,
):
    tenant, _field, device = world
    monkeypatch.setattr(service, "MQTTClient", _engaging(tenant))
    answer = await manual(tenant, device, "open_valve", {"duration_sec": 60})
    assert harness._wire() == ["OPEN", "CLOSE"]
    assert answer["sent"] is True and answer["closed_again"] == "killswitch:drill", answer
    await harness._release(tenant)
    closed = await manual(tenant, device, "close_valve")
    assert "closed_again" not in closed


async def test_without_a_switch_the_opening_stays(service, world, valve, open_by):
    await open_by("manual", 600)
    await _until(lambda: _acked(world[0], "open"))
    assert valve.commands() == ["OPEN"] and service._checks_owed == {}


async def test_a_switch_that_could_not_be_read_after_the_open_is_asked_again(
    service, world, valve, open_by, monkeypatch
):
    """An outage alone closes no valve; the switch does as soon as it can be read."""
    tenant, _field, _device = world
    consult, unreadable = service._consult_killswitch, []

    async def after_publish(tenant_id, field_id, valve_id, command=None):
        if _Broker.published and not unreadable:
            unreadable.append(1)
            pool, service._pool = service._pool, None
            try:
                return await consult(tenant_id, field_id, valve_id, command)
            finally:
                service._pool = pool
        return await consult(tenant_id, field_id, valve_id, command)

    monkeypatch.setattr(service, "_consult_killswitch", after_publish)
    monkeypatch.setattr(service, "MQTTClient", _engaging(tenant))
    await open_by("manual", 600)
    assert unreadable and len(service._checks_owed) == 1
    assert harness._wire() == ["OPEN"]
    await service._repeat_for(tenant)
    assert harness._wire() == ["OPEN", "CLOSE"] and service._checks_owed == {}


# ══ C2. a repeated CLOSE after an OPEN ═══════════════════════════════════════
@pytest.mark.parametrize("between", ["manual", "another replica", "nothing", "not handed over"])
async def test_an_open_in_between_ends_the_deduplication_of_a_close_rule(
    service,
    world,
    valve,
    manual,
    process,
    replica,
    monkeypatch,
    between,  # noqa: F811
):
    tenant, field, device = world
    await harness._add_rule(tenant, field, device, "close_valve", {})
    await _admin("UPDATE automation_rules SET cooldown_sec = 0 WHERE tenant_id = $1::uuid", tenant)

    async def rain():
        return await service.evaluate_rules("soil_moisture", 42.0, tenant, field)

    await rain()
    await _until(lambda: _acked(tenant, "close"))
    if between == "manual":
        await manual(tenant, device, "open_valve", {"duration_sec": 600})
    elif between == "another replica":
        await _open_row(await replica(), tenant, device, 600, "published")
    elif between == "not handed over":
        monkeypatch.setattr(service, "MQTTClient", _Down)
        await manual(tenant, device, "open_valve", {"duration_sec": 600})
        monkeypatch.setattr(service, "MQTTClient", _Edge)
    await rain()
    closes = harness._wire().count("CLOSE")
    assert closes == (2 if between in ("manual", "another replica") else 1)
    await rain()
    assert harness._wire().count("CLOSE") == closes, "the window counts again from there"


async def test_the_owners_sequence_of_two_closes_around_an_opening(service, world, valve, manual):
    """C17 closes; its repeat 3 s later is ignored; O18 opens; C19 closes at once although the
    rule rests for an hour; an old copy of O18 that arrives late moves nothing."""
    tenant, field, device = world
    wire = harness._Broker.published
    rule = await harness._add_rule(tenant, field, device, "close_valve", {})
    await _admin("UPDATE automation_rules SET cooldown_sec = 3600 WHERE rule_id = $1::uuid", rule)
    accepted, applied = valve.cs.ACCEPT, []

    async def dry():
        return await service.evaluate_rules("soil_moisture", 42.0, tenant, field)

    async def answered(count: int) -> None:
        await _until(lambda: len(valve.got) == count)
        await _until(lambda: _acked(tenant, "close" if valve.got[-1][0] == "CLOSE" else "open"))

    await dry()  # C17
    await answered(1)
    await _admin(
        "UPDATE device_commands_log SET sent_at = sent_at - interval '3 seconds' "
        "WHERE tenant_id = $1::uuid",
        tenant,
    )
    await dry()
    assert harness._wire() == ["CLOSE"], "the repeat within the window is not sent"

    await manual(tenant, device, "open_valve", {"duration_sec": 600})  # O18
    await answered(2)
    old_open = json.loads(wire[-1][1])
    began = time.monotonic()
    await dry()  # C19
    assert harness._wire() == ["CLOSE", "OPEN", "CLOSE"]
    assert time.monotonic() - began < 1.0
    await answered(3)

    applied = [(command, verdict) for command, _id, verdict, _at, _ctr in valve.got]
    assert applied == [("CLOSE", accepted), ("OPEN", accepted), ("CLOSE", accepted)]
    numbers = [got[4] for got in valve.got]
    assert numbers == sorted(set(numbers)), "each command is numbered above the one before"
    last = valve.state.last_ctr
    await valve.receive(old_open)
    assert valve.got[-1][0] == "OPEN" and valve.got[-1][2] == valve.cs.REJ_REPLAY
    assert valve.state.last_ctr == last, "the device keeps the number of C19"


# ══ C3. a CLOSE does not wait for an OPEN of another reading ═════════════════
async def _listen(service, monkeypatch, *readings) -> asyncio.Task:
    """The real listener over a client that delivers ``readings`` (topic, value, device)."""
    edge = service.MQTTClient

    class Telemetry(edge):
        async def subscribe(self, topic, qos=0):
            self.subscribed = True

        @property
        def messages(self):
            async def stream():
                for topic, body in readings:
                    yield SimpleNamespace(
                        topic=SimpleNamespace(value=topic),
                        payload=json.dumps(body).encode(),
                        retain=False,
                    )
                    await asyncio.sleep(0.05)
                await asyncio.sleep(3600)

            return stream()

    monkeypatch.setattr(service, "MQTTClient", Telemetry)
    return asyncio.create_task(service.mqtt_sensor_listener())


@pytest.mark.parametrize("same_field", [True, False])
async def test_a_close_does_not_wait_for_a_slow_open_of_an_earlier_reading(
    service, world, valve, monkeypatch, same_field
):
    tenant, field, device = world
    other_field, slow = "fld_" + uuid.uuid4().hex[:8], "valve-slow-" + uuid.uuid4().hex[:6]
    opening_field = field if same_field else other_field
    released = asyncio.Event()

    class SlowOpen(_Edge):
        async def publish(self, topic, message, qos=0):
            if json.loads(message)["cmd"] == "OPEN":
                await released.wait()
            await super().publish(topic, message, qos)

    monkeypatch.setattr(service, "MQTTClient", SlowOpen)
    await _admin(
        "INSERT INTO fields (field_id, name, tenant_id) VALUES ($1, $1, $2::uuid)",
        other_field,
        tenant,
    )
    listener = None
    try:
        await _admin(
            "INSERT INTO iot_devices (device_id, tenant_id, name, type, field_id, status) "
            "VALUES ($1, $2::uuid, $1, 'actuator', $3, 'online')",
            slow,
            tenant,
            opening_field,
        )
        await harness._add_rule(tenant, opening_field, slow, "open_valve", {"duration_sec": 60})
        await harness._add_rule(tenant, field, device, "close_valve", {})
        await _admin(
            "UPDATE automation_rules SET trigger_sensor = 'rain' "
            "WHERE tenant_id = $1::uuid AND action_command = 'close_valve'",
            tenant,
        )
        listener = await _listen(
            service,
            monkeypatch,
            (f"sahool/{tenant}/{opening_field}/telemetry/soil_moisture", _reading(slow)),
            (f"sahool/{tenant}/{field}/telemetry/rain", _reading(device)),
        )
        await _until(lambda: "CLOSE" in harness._wire(), seconds=3)
        assert harness._wire() == ["CLOSE"], "the OPEN is still on its way"
        released.set()
        await _until(lambda: harness._wire() == ["CLOSE", "OPEN"])
    finally:
        released.set()
        if listener is not None:
            listener.cancel()
            await asyncio.gather(listener, return_exceptions=True)
        await _admin("DELETE FROM iot_devices WHERE device_id = $1", slow)
        await _admin("DELETE FROM fields WHERE field_id = $1", other_field)


def _reading(device: str) -> dict:
    return {"device_id": device, "value": 42.0}


async def test_an_open_that_waited_behind_a_close_of_a_later_reading_is_not_sent(service, world):
    """Its reading is older than the CLOSE. Nor does one open that waited longer than an OPEN may."""
    tenant, field, device = world
    await harness._add_rule(tenant, field, device, "open_valve", {"duration_sec": 60})
    waiting = []
    await service.evaluate_rules(
        "soil_moisture", 42.0, tenant, field, later=lambda key, work: waiting.append((key, work))
    )
    [(key, work)] = waiting
    assert key == tenant and harness._wire() == []
    service._note_close(tenant, device, None)
    await work()
    assert harness._wire() == []
    old = service._Reading(time.time_ns() // 1000 - int((WINDOW + 1) * 1e6))
    service._closes.clear()
    assert await service.evaluate_rules("soil_moisture", 42.0, tenant, field, openings_of=old) == []
    fresh = service._Reading(time.time_ns() // 1000)
    await service.evaluate_rules("soil_moisture", 42.0, tenant, field, openings_of=fresh)
    assert harness._wire() == ["OPEN"]


async def test_a_close_that_is_not_repeated_still_stops_an_open_that_waits(service, world):
    """CLOSE rule, an OPEN reading that has to wait, the CLOSE rule again. The second CLOSE is the
    same one, so it is not sent; the OPEN was asked for before it all the same."""
    tenant, field, device = world
    await harness._add_rule(tenant, field, device, "open_valve", {"duration_sec": 60})
    await harness._add_rule(tenant, field, device, "close_valve", {})
    await _admin(
        "UPDATE automation_rules SET trigger_sensor = 'rain' "
        "WHERE tenant_id = $1::uuid AND action_command = 'close_valve'",
        tenant,
    )
    waiting = []
    await service.evaluate_rules("rain", 42.0, tenant, field)
    await service.evaluate_rules(
        "soil_moisture", 42.0, tenant, field, later=lambda _key, work: waiting.append(work)
    )
    [again] = await service.evaluate_rules("rain", 42.0, tenant, field)
    assert again["deduped"] is True and harness._wire() == ["CLOSE"]
    [work] = waiting
    await work()
    assert harness._wire() == ["CLOSE"]
    await service.evaluate_rules("soil_moisture", 42.0, tenant, field)
    assert harness._wire() == ["CLOSE", "OPEN"], "a later reading may open"


# ══ C4. an OPEN must fit into what is left of its plan's window ══════════════
@pytest.mark.parametrize(
    ("left", "opens"), [(5.0, False), (59.0, False), (62.0, True), (None, True), ("absent", True)]
)
async def test_an_open_that_no_longer_fits_its_plan_window_is_refused_by_name(
    service,
    world,
    valve,
    dispatch,
    left,
    opens,  # noqa: F811
):
    """decision-service checks it when the request is created; the claim says what is left."""
    tenant, _field, device = world
    claim = {} if left == "absent" else {"plan_window_remaining_s": left}
    seen = await dispatch(
        tenant, _now_item(device, "open_valve", {"duration_sec": 60}), claim=claim
    )
    [receipt] = seen.receipts
    assert harness._wire() == (["OPEN"] if opens else [])
    if opens:
        assert receipt["receipt_status"] == "accepted"
    else:
        assert receipt["receipt_status"] == "failed"
        assert seen.reasons == ["duration_exceeds_plan_window"]
        assert await _log(tenant) == []


async def test_a_slow_broker_does_not_carry_an_open_past_its_window(
    service,
    world,
    valve,
    dispatch,
    monkeypatch,  # noqa: F811
):
    tenant, _field, device = world

    class Slow(_Edge):
        async def __aenter__(self):
            await asyncio.sleep(0.8)
            return self

    monkeypatch.setattr(service, "MQTTClient", Slow)
    seen = await dispatch(
        tenant,
        _now_item(device, "open_valve", {"duration_sec": 60}),
        claim={"plan_window_remaining_s": 60.5},
    )
    assert seen.receipts[0]["receipt_status"] == "failed" and harness._wire() == []


async def test_the_recovery_of_an_open_that_ran_is_no_refusal(
    service,
    world,
    valve,
    dispatch,  # noqa: F811
):
    """Its receipt was lost and the window is over by now. The OPEN did go out, once."""
    tenant, _field, device = world
    item = _now_item(device, "open_valve", {"duration_sec": 60})
    await dispatch(tenant, item)
    seen = await dispatch(tenant, recovery=(item,), claim={"plan_window_remaining_s": 1.0})
    assert harness._wire() == ["OPEN"]
    assert [r["receipt_status"] for r in seen.receipts] == ["accepted"]


async def test_a_close_is_not_held_by_the_window(service, world, dispatch):  # noqa: F811
    tenant, _field, device = world
    await dispatch(
        tenant, _now_item(device, "close_valve", {}), claim={"plan_window_remaining_s": -5.0}
    )
    assert harness._wire() == ["CLOSE"]


# ══ #2031. what the log says about an OPEN whose publish went wrong ══════════
@pytest.mark.parametrize("origin", ["manual", "rules", "dispatch"])
@pytest.mark.parametrize(
    ("broker", "state", "reason"),
    [
        (_Down, "publish_failed", "not_handed_to_broker"),
        (_NoAnswer, "queued", "publish_outcome_unknown"),
        (_Edge, "published", None),
    ],
)
async def test_the_log_tells_a_message_never_handed_over_from_one_nobody_confirmed(
    service, world, valve, open_by, monkeypatch, origin, broker, state, reason
):
    valve.acks = False
    monkeypatch.setattr(service, "MQTTClient", broker)
    with contextlib.suppress(Exception):  # the manual route answers with an error of its own
        await open_by(origin, 60)
    [row] = await _log(world[0])
    assert (row["delivery_state"], row["delivery_reason"]) == (state, reason)


async def test_a_rule_whose_publish_ends_unexpectedly_counts_as_possibly_sent(
    service, world, open_by, monkeypatch
):
    async def broken(*_a, **_k):
        raise RuntimeError("after the hand-over, for all anyone knows")

    monkeypatch.setattr(service, "send_mqtt_command", broken)
    await open_by("rules", 60)
    [row] = await _log(world[0])
    assert (row["delivery_state"], row["delivery_reason"]) == ("queued", "publish_outcome_unknown")


@pytest.mark.parametrize("origin", ["manual", "dispatch"])
async def test_the_devices_acknowledgement_settles_an_open_whose_puback_was_lost(
    service, world, valve, open_by, monkeypatch, origin
):
    tenant, _field, _device = world
    monkeypatch.setattr(service, "MQTTClient", _EdgeWithoutPuback)
    await open_by(origin, 60)
    await _until(lambda: _acked(tenant, "open"))
    [row] = await _log(tenant)
    assert (row["status"], row["delivery_reason"]) == ("sent", "applied")
    assert row["published_at"] == row["sent_at"], "the earliest it can have gone out"
    assert row["device_acked_at"] > row["published_at"]


async def test_the_acknowledgement_settles_the_open_of_a_process_that_died(service, world):
    """Nothing says how the publish ended. The ack waits a moment for that, then counts."""
    tenant, _field, device = world
    cid = await harness._queue(service, tenant, device, "open_valve", {"duration_sec": 60})
    decision = await harness._ack(service, tenant, device, cid)
    assert decision.accepted and decision.target == "device_acked"
    [row] = await _log(tenant)
    assert (row["delivery_state"], row["published_at"]) == ("device_acked", row["sent_at"])


async def test_an_acknowledgement_after_the_deadline_changes_nothing(
    service, world, valve, open_by, monkeypatch
):
    tenant, _field, device = world
    valve.acks = False
    monkeypatch.setattr(service, "MQTTClient", _EdgeWithoutPuback)
    await open_by("manual", 60)
    [row] = await _log(tenant)
    await harness._age(tenant, row["command_id"], 300)
    assert not (await harness._ack(service, tenant, device, row["command_id"])).accepted
    [row] = await _log(tenant)
    assert row["delivery_state"] == "expired" and row["device_acked_at"] is None
    assert row["delivery_reason"] == "ack_after_expiry"


async def test_an_unconfirmed_publish_nobody_answered_expires_as_possibly_sent(
    service, world, valve, open_by, monkeypatch
):
    tenant, _field, _device = world
    monkeypatch.setattr(service, "MQTTClient", _NoAnswer)
    await open_by("manual", 60)
    [row] = await _log(tenant)
    await harness._age(tenant, row["command_id"], 300)
    await harness._expire(service, tenant)
    [row] = await _log(tenant)
    assert (row["delivery_state"], row["delivery_reason"]) == ("expired", "publication_unconfirmed")


async def test_a_refusal_does_not_prove_that_an_unconfirmed_open_ran(service, world):
    """``rejected`` answers a copy; it settles nothing, and the row stays possibly sent."""
    tenant, _field, device = world
    cid = await harness._queue(service, tenant, device, "open_valve", {"duration_sec": 60})
    assert (await harness._ack(service, tenant, device, cid, "rejected")).target is None
    [row] = await _log(tenant)
    assert (row["delivery_state"], row["published_at"]) == ("queued", None)


@pytest.mark.parametrize(("reason", "held"), [("not_handed_to_broker", False), (None, True)])
async def test_an_earlier_versions_publish_failed_counts_as_possibly_sent(
    service, world, reason, held
):
    tenant, _field, device = world
    cid = await harness._queue(service, tenant, device, "open_valve", {"duration_sec": 600})
    await _admin(
        "UPDATE device_commands_log SET delivery_state = 'publish_failed', delivery_reason = $2 "
        "WHERE command_id = $1",
        cid,
        reason,
    )
    again = await harness._try_open(service, tenant, device)
    assert again.may_publish is not held
    assert again.reason == ("device_already_open" if held else None)
