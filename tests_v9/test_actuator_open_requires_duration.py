"""ACTUATOR-OPEN-WITHOUT-DURATION-01 + ACTUATOR-KILLSWITCH-BLOCKS-CLOSE-01 — every emitting path.

The rule (ADR-0048): a command that opens water is refused unless ``duration_sec`` is a JSON
number, finite, positive, a whole number of seconds and no more than the firmware ceiling
(``VALVE_MAX_OPEN_MS`` = 1800 s). A close is never held by this rule, nor by the kill switch.

Measured here, path by path, on the real functions with the broker and the database replaced:

* the shared validator and the wire translation (``_to_firmware_wire``);
* the MQTT publisher (``send_mqtt_command``): nothing reaches the broker on a refusal, and a
  valid open carries ``payload.duration_ms`` signed into the v2 message (what the firmware reads);
* the manual route (422 before authorization, the switch, the queue or the broker);
* the rules engine (``evaluate_rules``): refused before the registry, the switch, the queue and
  the broker, recorded ``rejected``; and the jsonb ``action_payload`` asyncpg returns as text is
  decoded (it used to make every rule command raise);
* compensation (``_compensate``): an inverse OPEN without a duration is refused, recorded;
* the decision dispatch consumer: refused with a failed receipt, nothing queued or published;
* decision-service: an opening equipment request without a bounded duration is never queued;
* the kill switch: an OPEN under an engaged switch is held, a CLOSE is not — not even when the
  pool cannot lend a connection.

Honesty limit: this proves what the server would send. Whether the valve closes is the
firmware's doing; ``test_firmware_*`` below read its source, they do not run it on a device.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import sys
import types
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.security]

ROOT = Path(__file__).resolve().parents[1]
SERVICE = ROOT / "services" / "actuator-service"
FIRMWARE = ROOT / "firmware" / "esp32_mesh_gateway" / "esp32_mesh_gateway.ino"
TENANT = "11111111-1111-1111-1111-111111111111"
MASTER = "open-duration-master-" + "m" * 32

OPEN_COMMANDS = ("open", "open_valve", "on", "start", "start_irrigation", "irrigate")
CLOSE_COMMANDS = ("close", "close_valve", "off", "stop", "stop_irrigation")

#: (payload, refusal code) — every way an opening duration can be wrong.
BAD_DURATIONS = [
    ({}, "open_command_requires_duration_sec"),
    ({"duration_sec": None}, "open_command_requires_duration_sec"),
    ({"duration_sec": 0}, "invalid_duration_sec"),
    ({"duration_sec": 0.0}, "invalid_duration_sec"),
    ({"duration_sec": -1}, "invalid_duration_sec"),
    ({"duration_sec": -60.0}, "invalid_duration_sec"),
    ({"duration_sec": float("nan")}, "invalid_duration_sec"),
    ({"duration_sec": float("inf")}, "invalid_duration_sec"),
    ({"duration_sec": float("-inf")}, "invalid_duration_sec"),
    ({"duration_sec": "600"}, "invalid_duration_sec"),
    ({"duration_sec": "abc"}, "invalid_duration_sec"),
    ({"duration_sec": True}, "invalid_duration_sec"),
    ({"duration_sec": [600]}, "invalid_duration_sec"),
    ({"duration_sec": 0.5}, "duration_sec_not_whole_seconds"),
    ({"duration_sec": 59.9}, "duration_sec_not_whole_seconds"),
    ({"duration_sec": 1801}, "duration_exceeds_device_max"),
    ({"duration_sec": 1800.5}, "duration_sec_not_whole_seconds"),
    ({"duration_sec": 7200}, "duration_exceeds_device_max"),
    ({"duration_sec": 1801.0}, "duration_exceeds_device_max"),
    ({"duration_sec": 1e308}, "duration_exceeds_device_max"),
    ({"duration_sec": 10**400}, "duration_exceeds_device_max"),
]


# ── loader ───────────────────────────────────────────────────────────────────
def _stub_missing_dependencies() -> list[str]:
    inserted: list[str] = []
    for name, build in (
        ("asyncpg", lambda m: setattr(m, "Pool", object)),
        ("jwt", lambda m: setattr(m, "decode", lambda *_a, **_k: {})),
        ("aiomqtt", lambda m: setattr(m, "Client", object)),
    ):
        if name in sys.modules:
            continue
        try:
            __import__(name)
            continue
        except ImportError:
            pass
        stub = types.ModuleType(name)
        build(stub)
        sys.modules[name] = stub
        inserted.append(name)
    return inserted


@pytest.fixture
def act(monkeypatch):
    stubbed = _stub_missing_dependencies()
    monkeypatch.setenv("ACTUATOR_MODE", "real")
    monkeypatch.setenv("JWT_SECRET_KEY", "t" * 32)
    monkeypatch.setenv("CMD_HMAC_MASTER_KEY", MASTER)
    monkeypatch.delenv("ACTUATOR_LEGACY_V1_DEVICES", raising=False)
    for var in ("DENYLIST_REDIS_URL", "REDIS_URL", "SAHOOL_ENV"):
        monkeypatch.delenv(var, raising=False)
    monkeypatch.syspath_prepend(str(SERVICE))
    monkeypatch.syspath_prepend(str(ROOT))
    names = ("actuator_runtime", "routers", "routers.commands")
    saved = {k: sys.modules.get(k) for k in names}
    for name in names:
        sys.modules.pop(name, None)
    try:
        spec = importlib.util.spec_from_file_location(
            "actuator_runtime", SERVICE / "actuator_runtime.py"
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules["actuator_runtime"] = mod
        spec.loader.exec_module(mod)
        mod._dedup_last_fired.clear()
        mod._trigger_since.clear()
        monkeypatch.setattr(mod, "ACTUATOR_IDEMPOTENCY_MODE", "local")
        yield mod
    finally:
        for name in names:
            sys.modules.pop(name, None)
        for name, value in saved.items():
            if value is not None:
                sys.modules[name] = value
        for name in stubbed:
            sys.modules.pop(name, None)


class _FakeMQTT:
    published: list[tuple[str, str]] = []

    def __init__(self, *_a, **_k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def publish(self, topic, message, qos=0):
        _FakeMQTT.published.append((topic, message))


@pytest.fixture
def broker(act, monkeypatch):
    _FakeMQTT.published = []
    monkeypatch.setattr(act, "MQTTClient", _FakeMQTT)
    monkeypatch.setattr(act, "ACTUATOR_MODE", "real")
    return _FakeMQTT.published


# ── 1. the shared validator and the wire translation ───────────────────────────
def test_the_ceiling_is_the_firmware_ceiling_one_number():
    from shared.actuation_duration import MAX_OPEN_DURATION_SEC

    src = FIRMWARE.read_text(encoding="utf-8")
    ms = int(re.search(r"#define\s+VALVE_MAX_OPEN_MS\s+(\d+)UL", src).group(1))
    assert MAX_OPEN_DURATION_SEC * 1000 == ms


@pytest.mark.parametrize(("payload", "reason"), BAD_DURATIONS)
@pytest.mark.parametrize("command", [c for c in OPEN_COMMANDS if c != "irrigate"])
def test_every_open_alias_refuses_a_bad_duration(act, command, payload, reason):
    assert act._to_firmware_wire(command, payload) == (None, reason)


@pytest.mark.parametrize(("payload", "reason"), BAD_DURATIONS)
def test_irrigate_refuses_a_bad_duration(act, payload, reason):
    expected = (
        "dose_command_requires_duration_sec"
        if reason == "open_command_requires_duration_sec"
        else reason
    )
    assert act._to_firmware_wire("irrigate", payload) == (None, expected)


@pytest.mark.parametrize("seconds", [1, 60, 600.0, 1800, 1800.0])
@pytest.mark.parametrize("command", OPEN_COMMANDS)
def test_a_bounded_whole_duration_opens(act, command, seconds):
    assert act._to_firmware_wire(command, {"duration_sec": seconds}) == ("OPEN", "ok")


@pytest.mark.parametrize(
    "payload",
    [
        {},
        None,
        {"duration_sec": "abc"},
        {"duration_sec": float("nan")},
        {"duration_sec": 10**400},
        {"duration_sec": 99999},
        {"duration_sec": -5, "duration_minutes": 7},
        {"duration_minutes": 10},
    ],
)
@pytest.mark.parametrize("command", CLOSE_COMMANDS)
def test_a_close_is_never_held_by_the_duration_rule(act, command, payload):
    assert act._to_firmware_wire(command, payload) == ("CLOSE", "ok")


# ── 2. the MQTT publisher ───────────────────────────────────────────────────────
async def _send(act, command, payload, device="valve-a"):
    return await act.send_mqtt_command(
        device, command, payload, command_id="cmd_t1", tenant_id=TENANT, field_id="field-9"
    )


@pytest.mark.parametrize(("payload", "reason"), BAD_DURATIONS)
async def test_publisher_sends_nothing_for_a_bad_opening(act, broker, payload, reason):
    assert await _send(act, "open_valve", payload) is False
    assert broker == [], f"published an open refused for {reason}"


@pytest.mark.parametrize("seconds", [1, 90, 1800])
async def test_publisher_carries_the_signed_duration_to_the_device(act, broker, seconds):
    assert await _send(act, "open_valve", {"duration_sec": seconds}) is True
    [(topic, raw)] = broker
    body = json.loads(raw)
    assert topic == "sahool/actuator/valve-a/command"
    assert body["cmd"] == "OPEN"
    # The firmware reads payload.duration_ms (jsonUint) and closes the valve when it elapses.
    assert body["payload"]["duration_ms"] == seconds * 1000
    cs = act.cs
    key = cs.derive_device_key(MASTER, cs.canonical_tenant(TENANT), "valve-a")
    expected = cs.sign_command(
        key,
        tenant=body["tenant"],
        device=body["device"],
        field=body["field"],
        command_id=body["id"],
        cmd="OPEN",
        duration_ms=seconds * 1000,
        iat=body["iat"],
        exp=body["exp"],
        ctr=body["ctr"],
    )
    assert body["sig"] == expected, "the duration is not inside the v2 signature"


@pytest.mark.parametrize(
    "payload", [{"duration_sec": float("nan")}, {"duration_sec": 10**400}, {"duration_sec": "x"}]
)
async def test_publisher_sends_a_close_with_a_bad_duration_as_valid_json(act, broker, payload):
    assert await _send(act, "close_valve", payload) is True
    [(_topic, raw)] = broker
    body = json.loads(raw)  # strict JSON: NaN would make the firmware drop the close
    assert body["cmd"] == "CLOSE"
    assert "duration_sec" not in body["payload"] and "duration_ms" not in body["payload"]
    assert "NaN" not in raw


# ── 3. the manual route ─────────────────────────────────────────────────────────
@pytest.mark.parametrize(("payload", "reason"), BAD_DURATIONS)
async def test_manual_route_refuses_before_any_work(act, broker, monkeypatch, payload, reason):
    import routers.commands as router_mod
    from fastapi import HTTPException

    monkeypatch.setattr(act, "FEATURE_MANUAL_ACTUATOR_COMMANDS", "true")
    authorize = AsyncMock(return_value="field-9")
    prepare = AsyncMock()
    monkeypatch.setattr(act, "_authorize_device_control", authorize)
    monkeypatch.setattr(act, "_prepare_publication", prepare)
    req = act.CommandRequest(device_id="valve-a", command="open_valve", payload=payload)
    with pytest.raises(HTTPException) as exc:
        await router_mod.send_command(req, claims={"tenant_id": TENANT, "role": "owner"})
    assert exc.value.status_code == 422
    assert exc.value.detail["reason"] == reason
    authorize.assert_not_awaited()
    prepare.assert_not_awaited()
    assert broker == []


# ── 4. the rules engine ─────────────────────────────────────────────────────────
class _Conn:
    def __init__(self, db):
        self._db = db

    def transaction(self):
        class _Tx:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

        return _Tx()

    async def execute(self, *_a):
        return "OK"

    async def fetch(self, *_a):
        return list(self._db.rules)


class _DB:
    def __init__(self, rules, *, broken=False):
        self.rules = rules
        self.broken = broken

    def acquire(self):
        db = self

        class _Ctx:
            async def __aenter__(self):
                db.acquired += 1
                # `broken`: the second loan fails (after the rules were read).
                if db.broken and db.acquired == 2:
                    raise ConnectionError("pool exhausted")
                return _Conn(db)

            async def __aexit__(self, *_exc):
                return False

        return _Ctx()

    acquired = 0


class _SwitchConn:
    def __init__(self, rows):
        self._rows = rows

    def transaction(self):
        return _Conn(None).transaction()

    async def execute(self, *_a):
        return "OK"

    async def fetch(self, *_a):
        return self._rows


def _rule(command="open_valve", payload="{}", rule_id="rule-1"):
    return {
        "rule_id": rule_id,
        "trigger_operator": ">",
        "trigger_threshold": 10,
        "trigger_duration_sec": 0,
        "action_device": "valve-a",
        "action_command": command,
        "action_payload": payload,  # asyncpg returns jsonb as text
        "max_daily_runs": None,
        "cooldown_sec": 0,
        "last_triggered": None,
        "today_run_count": 0,
        "last_reset_date": None,
        "time_window_start": None,
        "time_window_end": None,
        "days_of_week": None,
    }


@pytest.fixture
def rules(act, monkeypatch):
    trace = SimpleNamespace(sent=[], logs=[], prepared=[], switch=[], registry=[], engaged=False)

    async def send(device, command, payload, **_kw):
        trace.sent.append((device, command, payload))
        return True

    async def log(**kw):
        trace.logs.append(kw)

    async def prepare(**kw):
        trace.prepared.append(kw)
        return act._Publication(kw["command_id"], True, True, None)

    async def registry(tenant_id, device_id):
        trace.registry.append(device_id)
        return {"device_id": device_id, "tenant_id": TENANT, "type": "actuator", "field_id": "f1"}

    async def switch(_conn, tenant_id, *, field_id=None, valve_id=None, command=None):
        # The real consultation, on a database that holds an engaged tenant switch or none.
        from shared.actuation_killswitch import is_actuation_halted as real

        trace.switch.append(command)
        rows = (
            [
                {
                    "scope": "tenant",
                    "field_id": None,
                    "valve_id": None,
                    "active": True,
                    "reason": "engaged",
                    "expires_at": None,
                }
            ]
            if trace.engaged
            else []
        )
        return await real(
            _SwitchConn(rows), tenant_id, field_id=field_id, valve_id=valve_id, command=command
        )

    monkeypatch.setattr(act, "send_mqtt_command", send)
    monkeypatch.setattr(act, "log_command", log)
    monkeypatch.setattr(act, "_prepare_publication", prepare)
    monkeypatch.setattr(act, "_registry_device", registry)
    monkeypatch.setattr(act, "is_actuation_halted", switch)
    monkeypatch.setattr(act, "FEATURE_AUTOMATION_RULES_ACTUATION", "true")
    return trace


def _json(payload: dict) -> str:
    return json.dumps(payload, allow_nan=True)


@pytest.mark.parametrize(("payload", "reason"), [p for p in BAD_DURATIONS if p[0] != {}])
async def test_rule_refuses_a_bad_opening_before_any_work(act, rules, monkeypatch, payload, reason):
    monkeypatch.setattr(act, "_pool", _DB([_rule(payload=_json(payload))]))
    out = await act.evaluate_rules("soil_moisture", 42.0, TENANT, "f1")
    assert out[0]["rejected"] == reason and out[0]["sent"] is False
    assert rules.sent == [] and rules.prepared == [] and rules.switch == [] and rules.registry == []
    [logged] = rules.logs
    assert logged["status"] == "rejected" and logged["payload"]["reason"] == reason


async def test_rule_with_an_empty_payload_is_refused(act, rules, monkeypatch):
    monkeypatch.setattr(act, "_pool", _DB([_rule(payload="{}")]))
    out = await act.evaluate_rules("soil_moisture", 42.0, TENANT, "f1")
    assert out[0]["rejected"] == "open_command_requires_duration_sec"
    assert rules.sent == [] and rules.prepared == []


@pytest.mark.parametrize("raw", ['{"duration_sec": 600}', {"duration_sec": 600}])
async def test_rule_with_a_bounded_duration_publishes_it(act, rules, monkeypatch, raw):
    monkeypatch.setattr(act, "_pool", _DB([_rule(payload=raw)]))
    out = await act.evaluate_rules("soil_moisture", 42.0, TENANT, "f1")
    assert out[0]["sent"] is True, out
    assert rules.sent == [("valve-a", "open_valve", {"duration_sec": 600})]
    assert rules.prepared[0]["payload"] == {"duration_sec": 600}


async def test_rule_with_an_unreadable_payload_is_refused(act, rules, monkeypatch):
    monkeypatch.setattr(act, "_pool", _DB([_rule(payload="[1, 2]")]))
    out = await act.evaluate_rules("soil_moisture", 42.0, TENANT, "f1")
    assert out[0]["rejected"] == "invalid_action_payload" and rules.sent == []


async def test_rule_close_needs_no_duration(act, rules, monkeypatch):
    monkeypatch.setattr(act, "_pool", _DB([_rule(command="close_valve", payload="{}")]))
    out = await act.evaluate_rules("soil_moisture", 42.0, TENANT, "f1")
    assert out[0]["sent"] is True and rules.sent == [("valve-a", "close_valve", {})]


# ── 5/6. the kill switch on the rules path ─────────────────────────────────────
async def test_rule_open_under_an_engaged_switch_is_held(act, rules, monkeypatch):
    rules.engaged = True
    monkeypatch.setattr(act, "_pool", _DB([_rule(payload='{"duration_sec": 60}')]))
    out = await act.evaluate_rules("soil_moisture", 42.0, TENANT, "f1")
    assert out[0]["halted"] is True and rules.sent == [] and rules.prepared == []


async def test_rule_close_under_an_engaged_switch_is_sent(act, rules, monkeypatch):
    rules.engaged = True
    monkeypatch.setattr(act, "_pool", _DB([_rule(command="close_valve")]))
    out = await act.evaluate_rules("soil_moisture", 42.0, TENANT, "f1")
    assert out[0]["sent"] is True and rules.sent == [("valve-a", "close_valve", {})]


async def test_rule_close_is_sent_when_the_pool_cannot_lend_a_connection(act, rules, monkeypatch):
    """Fail-safe toward closing: the switch's database is unreachable after the rule read."""
    from shared import actuation_killswitch as ks

    monkeypatch.setattr(act, "is_actuation_halted", ks.is_actuation_halted)
    monkeypatch.setattr(act, "_pool", _DB([_rule(command="close_valve")], broken=True))
    await act.evaluate_rules("soil_moisture", 42.0, TENANT, "f1")
    assert rules.sent == [("valve-a", "close_valve", {})]


async def test_rule_open_is_held_when_the_pool_cannot_lend_a_connection(act, rules, monkeypatch):
    from shared import actuation_killswitch as ks

    monkeypatch.setattr(act, "is_actuation_halted", ks.is_actuation_halted)
    monkeypatch.setattr(act, "_pool", _DB([_rule(payload='{"duration_sec": 60}')], broken=True))
    out = await act.evaluate_rules("soil_moisture", 42.0, TENANT, "f1")
    assert out[0]["halted"] is True and rules.sent == []


# ── 7. compensation ─────────────────────────────────────────────────────────────
async def test_compensating_open_without_a_duration_is_refused(act, rules, monkeypatch):
    monkeypatch.setattr(act, "_pool", _DB([]))
    prior = [{"device": "valve-a", "command": "close_valve", "payload": {}, "rule_id": "r1"}]
    await act._compensate(prior, TENANT, "valve-b", "open_valve", field_id="f1")
    assert rules.sent == [] and rules.prepared == [] and rules.switch == []
    [logged] = rules.logs
    assert logged["status"] == "rejected" and logged["command"] == "open_valve"
    assert logged["payload"]["reason"] == "open_command_requires_duration_sec"


async def test_compensating_close_is_sent(act, rules, monkeypatch):
    monkeypatch.setattr(act, "_pool", _DB([]))
    prior = [{"device": "valve-a", "command": "open_valve", "payload": {"duration_sec": 60}}]
    await act._compensate(prior, TENANT, "valve-b", "open_valve", field_id="f1")
    assert [(d, c) for d, c, _p in rules.sent] == [("valve-a", "close_valve")]


# ── 8. the decision dispatch consumer ───────────────────────────────────────────
def _item(payload):
    return {
        "execution_request_id": "req-1",
        "target_id": "valve-a",
        "requested_at": "2026-12-23T08:00:00+00:00",
        "command_payload": {
            "device_id": "valve-a",
            "command": "open_valve",
            "field_id": "f1",
            "payload": payload,
        },
    }


@pytest.mark.parametrize(("payload", "reason"), [p for p in BAD_DURATIONS if p[0] != {}])
def test_dispatch_plan_refuses_a_bad_opening(act, payload, reason):
    plan = act._plan_dispatch_execution(_item(payload), allowlist={"low"})
    assert plan == ("unsupported_command", reason)


async def test_dispatch_consumer_refuses_with_a_failed_receipt_and_publishes_nothing(
    act, rules, monkeypatch
):
    calls = []

    async def decision(_client, method, path, _tenant, json_body=None):
        calls.append((method, path, json_body))
        if path.startswith("/v1/execution-requests/recovery"):
            return SimpleNamespace(status_code=200, json=lambda: {"items": []})
        if method == "GET":
            return SimpleNamespace(status_code=200, json=lambda: {"items": [_item({})]})
        return SimpleNamespace(status_code=200, json=lambda: {})

    monkeypatch.setattr(act, "_decision_request", decision)
    monkeypatch.setattr(act, "_pool", _DB([]))
    monkeypatch.setattr(act, "ACTUATOR_DELIVERY_TOKEN_KEY", "k" * 32)
    validate = AsyncMock(return_value=(True, "ok", "f1"))
    monkeypatch.setattr(act, "_validate_dispatch_device", validate)
    assert await act.run_dispatch_consumer_once(None, TENANT, allowlist={"low"}) == 1
    receipt = [b for m, p, b in calls if p.endswith("/receipt")][0]
    assert receipt["receipt_status"] == "failed"
    assert receipt["receipt_payload"]["reason"] == (
        "unsupported_command:open_command_requires_duration_sec"
    )
    assert rules.sent == [] and rules.prepared == []
    validate.assert_not_awaited()


# ── 9. decision-service: never queued ───────────────────────────────────────────
def _persistence():
    path = ROOT / "services" / "decision-service"
    sys.path.insert(0, str(path))
    try:
        spec = importlib.util.spec_from_file_location("_ds_persistence_t", path / "persistence.py")
        mod = importlib.util.module_from_spec(spec)
        spec.loader.exec_module(mod)
        return mod
    finally:
        sys.path.remove(str(path))


@pytest.fixture(scope="module")
def ds():
    try:
        return _persistence()
    except ImportError as exc:  # pragma: no cover - service deps missing in a slim env
        pytest.fail(f"decision-service persistence did not import: {exc}")


@pytest.mark.parametrize(("payload", "reason"), BAD_DURATIONS)
def test_decision_service_refuses_an_opening_request_without_a_bounded_duration(
    ds, payload, reason
):
    layers = [{"device_id": "v", "command": "open_valve"}, dict(payload)]
    assert ds._equipment_open_duration_violation(layers) == reason


def test_decision_service_reads_the_duration_where_the_actuator_reads_it(ds):
    # Only the nested payload reaches the device: an outer-only duration opens without one.
    outer_only = [{"command": "open", "duration_sec": 60}, {}]
    assert ds._equipment_open_duration_violation(outer_only) == "open_command_requires_duration_sec"
    differing = [{"command": "open", "duration_sec": 60}, {"duration_sec": 90}]
    assert ds._equipment_open_duration_violation(differing) == "conflicting_duration_fields"
    assert (
        ds._equipment_open_duration_violation([{"command": "open"}, {"duration_sec": 60}]) is None
    )


@pytest.mark.parametrize("command", CLOSE_COMMANDS)
def test_decision_service_close_request_needs_no_duration(ds, command):
    assert ds._equipment_open_duration_violation([{"command": command}, {}]) is None


# ── 10. what the firmware does (read from its source, not run on a device) ─────
def _fw() -> str:
    return FIRMWARE.read_text(encoding="utf-8")


def test_firmware_closes_the_valve_when_the_signed_duration_elapses():
    src = _fw()
    assert 'doc["payload"]["duration_ms"]' in src
    assert "valveRequestedMs = (unsigned long)m.duration_ms;" in src
    assert "(millis() - valveOpenedAt) >= valveRequestedMs" in src
    assert '"requested_duration_elapsed"' in src


def test_firmware_closes_locally_without_the_network():
    # Both timers run in loop() before mesh.update()/MQTT: a lost connection still closes.
    loop = _fw().split("void loop()", 1)[1]
    assert loop.index("VALVE_MAX_OPEN_MS") < loop.index("mesh.update()")
    assert loop.index("valveRequestedMs") < loop.index("mqttClient.connected()")


def test_firmware_a_repeated_open_does_not_restart_the_open_timer():
    assert "if (valveOpenedAt == 0) setRelay(true);" in _fw()


def test_firmware_boots_closed():
    setup = _fw().split("void setup()", 1)[1].split("void loop()", 1)[0]
    assert "setRelay(false);" in setup
    assert setup.index("setRelay(false);") < setup.index("mesh.init(")


def _plan_request(payload: dict, command: str = "open_valve"):
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    plan = {
        "decision_id": "dec_1",
        "decision_field_id": "f1",
        "plan_operation_type": "irrigation",
        "target_zone_ids": [],
        "required_resources": [{"target_id": "valve-7"}],
        "constraints": {},
        "planned_start": now - timedelta(minutes=5),
        "planned_end": now + timedelta(hours=2),
    }
    request = SimpleNamespace(
        target_type="equipment",
        target_id="valve-7",
        operation_type="irrigation",
        command_payload={
            "device_id": "valve-7",
            "command": command,
            "payload": {"field_id": "f1", **payload},
        },
    )
    return plan, request, now


@pytest.mark.parametrize(("payload", "reason"), BAD_DURATIONS)
def test_decision_service_create_path_refuses_the_request(ds, payload, reason):
    plan, request, now = _plan_request(payload)
    assert ds._execution_request_plan_violation(plan, request, now=now) == reason


def test_decision_service_create_path_accepts_a_bounded_opening_and_any_close(ds):
    plan, request, now = _plan_request({"duration_sec": 600})
    assert ds._execution_request_plan_violation(plan, request, now=now) is None
    plan, request, now = _plan_request({}, command="close_valve")
    assert ds._execution_request_plan_violation(plan, request, now=now) is None


# ══ Close-path safety (F2, case 9, F5) — follow-up to ADR-0048 ═════════════════════════════
class _FailingPool:
    """Every loan fails: the registry, the queue and the switch are all unreachable."""

    def acquire(self):
        class _Ctx:
            async def __aenter__(self):
                raise ConnectionError("database down")

            async def __aexit__(self, *_exc):
                return False

        return _Ctx()


class _HangingPool:
    """An exhausted pool: a loan never returns."""

    def acquire(self):
        class _Ctx:
            async def __aenter__(self):
                await asyncio.Event().wait()

            async def __aexit__(self, *_exc):
                return False

        return _Ctx()


class _RowPool:
    """A registry that answers with one device row."""

    def __init__(self, row):
        self.row = row

    def acquire(self):
        row = self.row

        class _C:
            def transaction(self):
                return _Conn(None).transaction()

            async def execute(self, *_a):
                return "OK"

            async def fetchrow(self, *_a):
                return row

        class _Ctx:
            async def __aenter__(self):
                return _C()

            async def __aexit__(self, *_exc):
                return False

        return _Ctx()


def _actuator_row(tenant=TENANT, *, status="online", seen_ago=10, field="f1"):
    from datetime import UTC, datetime, timedelta

    return {
        "device_id": "valve-a",
        "tenant_id": tenant,
        "type": "actuator",
        "field_id": field,
        "status": status,
        "last_seen_at": datetime.now(UTC) - timedelta(seconds=seen_ago),
    }


# ── F2: a CLOSE is not refused for liveness, risk or an unreachable registry ──
def test_dispatch_close_is_not_held_for_its_declared_risk(act):
    close = {"device_id": "valve-a", "command": "close_valve", "risk_level": "high", "payload": {}}
    assert act._plan_dispatch_execution({"command_payload": close}, allowlist={"low"})[0] == "send"
    opening = {
        "device_id": "valve-a",
        "command": "open_valve",
        "risk_level": "high",
        "payload": {"duration_sec": 60},
    }
    assert act._plan_dispatch_execution({"command_payload": opening}, allowlist={"low"}) == (
        "refused_risk",
        "high",
    )


@pytest.mark.parametrize(
    ("row_kw", "reason"),
    [
        ({"status": "offline"}, "device_not_online"),
        ({"seen_ago": 10_000}, "device_telemetry_stale"),
    ],
)
async def test_dispatch_close_is_not_held_for_liveness(act, monkeypatch, row_kw, reason):
    monkeypatch.setattr(act, "_pool", _RowPool(_actuator_row(**row_kw)))
    assert await act._validate_dispatch_device(TENANT, "valve-a", None, "close_valve") == (
        True,
        f"ok_close:{reason}",
        "f1",
    )
    ok, got, _field = await act._validate_dispatch_device(TENANT, "valve-a", None, "open_valve")
    assert (ok, got) == (False, reason)


async def test_dispatch_close_is_not_held_by_an_unreachable_registry(act, monkeypatch):
    monkeypatch.setattr(act, "_pool", _RowPool(_actuator_row()))
    assert (await act._validate_dispatch_device(TENANT, "valve-a", None, "open_valve"))[0]
    monkeypatch.setattr(act, "_pool", _FailingPool())
    assert await act._validate_dispatch_device(TENANT, "valve-a", None, "close_valve") == (
        True,
        "ok_close:device_registry_error",
        "f1",
    )
    assert (await act._validate_dispatch_device(TENANT, "valve-a", None, "open_valve"))[:2] == (
        False,
        "device_registry_error",
    )
    # The tenant check is not relaxed: another tenant cannot close this device from the cache.
    other = "22222222-2222-2222-2222-222222222222"
    assert not (await act._validate_dispatch_device(other, "valve-a", None, "close_valve"))[0]
    # Nor a device never read: there is no last read to trust.
    assert not (await act._validate_dispatch_device(TENANT, "valve-z", None, "close_valve"))[0]
    # A read that shows another owner replaces the cached one.
    monkeypatch.setattr(act, "_pool", _RowPool(_actuator_row(tenant=other)))
    await act._validate_dispatch_device(TENANT, "valve-a", None, "close_valve")
    monkeypatch.setattr(act, "_pool", _FailingPool())
    assert not (await act._validate_dispatch_device(TENANT, "valve-a", None, "close_valve"))[0]


def _close_item():
    return {
        "execution_request_id": "req-close",
        "target_id": "valve-a",
        "requested_at": "2026-12-23T08:00:00+00:00",
        "command_payload": {"device_id": "valve-a", "command": "close_valve", "payload": {}},
    }


async def test_dispatch_consumer_sends_a_close_when_the_database_is_down(act, broker, monkeypatch):
    """M14: the pre-claim switch consultation borrows no connection for a CLOSE."""
    act._remember_device("valve-a", _actuator_row())
    receipts = []

    async def decision(_client, method, path, _tenant, json_body=None):
        if path.startswith("/v1/execution-requests/recovery"):
            return SimpleNamespace(status_code=200, json=lambda: {"items": []})
        if method == "GET":
            return SimpleNamespace(status_code=200, json=lambda: {"items": [_close_item()]})
        if path.endswith("/receipt"):
            receipts.append(json_body)
        return SimpleNamespace(status_code=200, json=lambda: {})

    monkeypatch.setattr(act, "_decision_request", decision)
    monkeypatch.setattr(act, "_pool", _FailingPool())
    monkeypatch.setattr(act, "ACTUATOR_DELIVERY_TOKEN_KEY", "k" * 32)
    assert await act.run_dispatch_consumer_once(None, TENANT, allowlist={"low"}) == 1
    [receipt] = receipts
    assert receipt["receipt_status"] == "accepted", receipt
    assert receipt["receipt_payload"]["device_validation"] == "ok_close:device_registry_error"
    assert [json.loads(raw)["cmd"] for _t, raw in broker] == ["CLOSE"]


async def test_dispatch_consumer_holds_an_open_when_the_database_is_down(act, broker, monkeypatch):
    act._remember_device("valve-a", _actuator_row())
    item = _close_item()
    item["command_payload"] = {
        "device_id": "valve-a",
        "command": "open_valve",
        "payload": {"duration_sec": 60},
    }

    async def decision(_client, method, path, _tenant, json_body=None):
        if path.startswith("/v1/execution-requests/recovery"):
            return SimpleNamespace(status_code=200, json=lambda: {"items": []})
        if method == "GET":
            return SimpleNamespace(status_code=200, json=lambda: {"items": [item]})
        raise AssertionError("an OPEN was claimed while the kill switch could not be read")

    monkeypatch.setattr(act, "_decision_request", decision)
    monkeypatch.setattr(act, "_pool", _FailingPool())
    monkeypatch.setattr(act, "ACTUATOR_DELIVERY_TOKEN_KEY", "k" * 32)
    assert await act.run_dispatch_consumer_once(None, TENANT, allowlist={"low"}) == 0
    assert broker == []


async def test_runtime_switch_seam_lends_no_connection_to_a_close(act, monkeypatch):
    """M4: an exhausted pool cannot hold a CLOSE (an OPEN under it is the pool's problem)."""
    monkeypatch.setattr(act, "_pool", _HangingPool())
    answer = await asyncio.wait_for(
        act._consult_killswitch(TENANT, "f1", "valve-a", command="close_valve"), timeout=1.0
    )
    assert answer == (False, None)


async def test_manual_switch_seam_lends_no_connection_to_a_close(act, monkeypatch):
    import routers.commands as router_mod

    monkeypatch.setattr(act, "_pool", _HangingPool())
    answer = await asyncio.wait_for(
        router_mod._consult_killswitch(TENANT, "f1", "valve-a", "close_valve"), timeout=1.0
    )
    assert answer == (False, None)
    monkeypatch.setattr(act, "_pool", _FailingPool())
    halted, _reason = await router_mod._consult_killswitch(TENANT, "f1", "valve-a", "open_valve")
    assert halted is True, "a failed loan must hold an OPEN (fail closed)"


@pytest.fixture
def manual(act, monkeypatch):
    import routers.commands as router_mod

    monkeypatch.setattr(act, "FEATURE_MANUAL_ACTUATOR_COMMANDS", "true")
    monkeypatch.delenv("SAHOOL_ENV", raising=False)
    monkeypatch.setattr(act, "_revocation_client", lambda: None)
    return router_mod


async def _manual(router_mod, act, command, payload=None, tenant=TENANT):
    req = act.CommandRequest(device_id="valve-a", command=command, payload=payload or {})
    return await router_mod.send_command(req, claims={"tenant_id": tenant, "role": "owner"})


async def test_manual_close_is_sent_when_the_registry_is_down(act, broker, manual, monkeypatch):
    act._remember_device("valve-a", _actuator_row())
    monkeypatch.setattr(act, "_pool", _FailingPool())
    out = await _manual(manual, act, "close_valve")
    assert out["sent"] is True and out["command_id"].startswith("safestop_v1_"), out
    [(_topic, raw)] = broker
    body = json.loads(raw)
    assert (body["cmd"], body["field"]) == ("CLOSE", "f1")


async def test_manual_open_and_foreign_close_are_refused_when_the_registry_is_down(
    act, broker, manual, monkeypatch
):
    from fastapi import HTTPException

    act._remember_device("valve-a", _actuator_row())
    monkeypatch.setattr(act, "_pool", _FailingPool())
    with pytest.raises(HTTPException) as opened:
        await _manual(manual, act, "open_valve", {"duration_sec": 60})
    assert opened.value.status_code == 503
    with pytest.raises(HTTPException) as foreign:
        await _manual(manual, act, "close_valve", tenant="22222222-2222-2222-2222-222222222222")
    assert foreign.value.status_code == 503
    assert broker == []


async def test_rule_close_uses_the_last_registry_read_when_it_is_down(act, rules, monkeypatch):
    act._remember_device("valve-a", _actuator_row())

    async def down(_tenant, _device):
        raise ConnectionError("registry down")

    monkeypatch.setattr(act, "_registry_device", down)
    monkeypatch.setattr(
        act,
        "_pool",
        _DB([_rule(command="close_valve"), _rule(rule_id="r2", payload='{"duration_sec": 60}')]),
    )
    out = await act.evaluate_rules("soil_moisture", 42.0, TENANT, "f1")
    by = {o["command"]: o for o in out}
    assert by["close_valve"]["sent"] is True
    assert by["open_valve"]["rejected"] == "device_registry_error"
    assert [c for _d, c, _p in rules.sent] == ["close_valve"]


# ── case 9: a second OPEN while one may still be running ──
async def test_rule_skips_without_compensating_when_the_valve_is_already_open(
    act, rules, monkeypatch
):
    async def prepare(**kw):
        rules.prepared.append(kw)
        if kw["command"] == "open_valve" and kw["payload"].get("duration_sec") == 90:
            return act._Publication(kw["command_id"], False, False, "device_already_open")
        return act._Publication(kw["command_id"], True, True, None)

    monkeypatch.setattr(act, "_prepare_publication", prepare)
    first = _rule(rule_id="r1", payload='{"duration_sec": 60}')
    second = _rule(rule_id="r2", payload='{"duration_sec": 90}')
    second["action_device"] = "valve-b"
    monkeypatch.setattr(act, "_pool", _DB([first, second]))
    out = await act.evaluate_rules("soil_moisture", 42.0, TENANT, "f1")
    assert [o.get("reason") for o in out] == [None, "device_already_open"]
    # No compensation: the first valve's opening is not undone by the second's refusal.
    assert [(d, c) for d, c, _p in rules.sent] == [("valve-a", "open_valve")]


# ── F5: a refused rule writes one `rejected` row per window, not one per reading ──
async def test_a_refused_rule_is_recorded_once_per_window(act, rules, monkeypatch):
    monkeypatch.setattr(act, "_pool", _DB([_rule(payload="{}")]))
    for _ in range(5):
        out = await act.evaluate_rules("soil_moisture", 42.0, TENANT, "f1")
        assert out[0]["rejected"] == "open_command_requires_duration_sec"
    assert len(rules.logs) == 1
    monkeypatch.setattr(act, "ACTUATOR_DEDUP_WINDOW_SEC", 0.0)
    await act.evaluate_rules("soil_moisture", 42.0, TENANT, "f1")
    assert len(rules.logs) == 2, "a window of 0 records every refusal"


# ── F1: `sahool.actuator.dispatch.requested` carries no command; any consumer must use the rule ──
_DISPATCH_SUBJECT = "sahool.actuator.dispatch.requested"
_SUBJECT_PRODUCER = "services/sahool-platform/api/phase_runtime_workers.py"
#: Names the subject without consuming it to act: the JetStream stream definition (``sahool.>``
#: is what the stream stores, not a subscription that moves a device).
_SUBJECT_NON_CONSUMERS = {"shared/nats_stream_contract.py"}


def test_no_consumer_of_the_dispatch_subject_bypasses_the_duration_rule():
    """The message names a command id, protocol and target, not the command or its duration.

    Nothing consumes it today. A consumer added later would have to read the command from the
    dispatch row and publish it: it must then go through the duration rule. This pins that: any
    production module naming the subject (or a wildcard that covers it) other than its producer
    must call ``open_duration_refusal``, ``_to_firmware_wire`` or ``send_mqtt_command``.
    """
    names = re.compile(
        r"sahool\.actuator\.dispatch\.requested|sahool\.actuator\.(>|\*)|sahool\.actuator\.dispatch\.(>|\*)|\"sahool\.>\""
    )
    offenders = []
    for path in ROOT.rglob("*.py"):
        rel = path.relative_to(ROOT).as_posix()
        if (
            rel == _SUBJECT_PRODUCER
            or rel in _SUBJECT_NON_CONSUMERS
            or "/tests" in f"/{rel}"
            or path.name.startswith("test_")
            or rel.startswith(("tests_v9/", "tests/", "certification/", "scripts/"))
            or "/node_modules/" in rel
            or "/.venv/" in rel
        ):
            continue
        try:
            text = path.read_text(encoding="utf-8")
        except (UnicodeDecodeError, OSError):
            continue
        if not names.search(text):
            continue
        if not any(
            k in text for k in ("open_duration_refusal", "_to_firmware_wire", "send_mqtt_command")
        ):
            offenders.append(rel)
    assert offenders == [], f"consume {_DISPATCH_SUBJECT} without the duration rule: {offenders}"


def test_the_dispatch_subject_still_carries_no_command():
    """If the producer starts sending the command itself, this pin must be revisited."""
    src = (ROOT / _SUBJECT_PRODUCER).read_text(encoding="utf-8")
    block = src.split(f'"{_DISPATCH_SUBJECT}"', 1)[1].split("}", 1)[0]
    keys = set(re.findall(r'"(\w+)":', block))
    assert keys == {"command_id", "protocol", "target_id"}, keys


async def test_publisher_takes_a_close_field_from_the_last_registry_read(act, broker, monkeypatch):
    """A caller with no field (compensation of a field-less command): the v2 message needs one."""
    act._remember_device("valve-a", _actuator_row())
    monkeypatch.setattr(act, "_pool", _FailingPool())
    sent = await act.send_mqtt_command(
        "valve-a", "close_valve", {}, command_id="cmd_c1", tenant_id=TENANT, field_id=None
    )
    assert sent is True and json.loads(broker[0][1])["field"] == "f1"
    broker.clear()
    opened = await act.send_mqtt_command(
        "valve-a", "open_valve", {"duration_sec": 60}, command_id="cmd_o1", tenant_id=TENANT
    )
    assert opened is False and broker == [], "an OPEN must not take its field from the cache"


# ── N4: the recorded command is bound to the claimed request's plan ──
async def test_dispatch_records_the_claimed_plan_id_not_the_requesters(act, rules, monkeypatch):
    item = _item({"duration_sec": 60, "execution_plan_id": "plan_forged"})
    item["execution_plan_id"] = "plan_claimed"
    item["command_payload"]["execution_plan_id"] = "plan_forged_outer"

    async def decision(_client, method, path, _tenant, json_body=None):
        if path.startswith("/v1/execution-requests/recovery"):
            return SimpleNamespace(status_code=200, json=lambda: {"items": []})
        if method == "GET":
            return SimpleNamespace(status_code=200, json=lambda: {"items": [item]})
        return SimpleNamespace(status_code=200, json=lambda: {})

    monkeypatch.setattr(act, "_decision_request", decision)
    monkeypatch.setattr(act, "_pool", _DB([]))
    monkeypatch.setattr(act, "ACTUATOR_DELIVERY_TOKEN_KEY", "k" * 32)
    monkeypatch.setattr(
        act, "_validate_dispatch_device", AsyncMock(return_value=(True, "ok", "f1"))
    )
    assert await act.run_dispatch_consumer_once(None, TENANT, allowlist={"low"}) == 1
    [prepared] = rules.prepared
    assert prepared["payload"]["execution_plan_id"] == "plan_claimed"


def test_a_request_without_a_plan_id_drops_the_requesters(act):
    assert act._bind_execution_plan({"execution_plan_id": "x", "a": 1}, {}) == {"a": 1}


@pytest.mark.parametrize("layer", [0, 1])
def test_decision_service_refuses_a_command_naming_another_plan(ds, layer):
    plan, request, now = _plan_request({"duration_sec": 600})
    request.execution_plan_id = "plan_1"
    target = request.command_payload if layer == 0 else request.command_payload["payload"]
    target["execution_plan_id"] = "plan_other"
    assert ds._execution_request_plan_violation(plan, request, now=now) == "command_plan_mismatch"
    target["execution_plan_id"] = "plan_1"
    assert ds._execution_request_plan_violation(plan, request, now=now) is None
