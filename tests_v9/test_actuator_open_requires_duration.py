"""ACTUATOR-OPEN-WITHOUT-DURATION-01 + ACTUATOR-KILLSWITCH-BLOCKS-CLOSE-01 — every emitting path.

The rule (ADR-0048): a command that opens water is refused unless ``duration_sec`` is a JSON
number, finite, positive, a whole number of seconds and no more than the firmware ceiling
(``VALVE_MAX_OPEN_MS`` = 1800 s). A close is never held by this rule, nor by the kill switch.

Measured here on the real functions, with only the broker replaced and no database:

* the shared validator and the wire translation (``_to_firmware_wire``);
* the MQTT publisher (``send_mqtt_command``): nothing reaches the broker on a refusal, and a
  valid open carries ``payload.duration_ms`` signed into the v2 message (what the firmware reads);
  a publish whose outcome is unknown is not reported as a failure;
* the manual route (422 before authorization, the switch, the queue or the broker);
* the decision dispatch consumer's pure plan step;
* decision-service: an opening equipment request without a bounded duration is never queued.

Everything that reads or writes the database (the rules engine, compensation, the dispatch
consumer, the registry and its fallback, the kill switch, the hold of a second OPEN) is measured on
a live PostgreSQL in ``test_actuator_open_duration_live_pg.py``, with real pools: one with no
server behind it and one with every connection on loan. There is no stand-in connection here.

Honesty limit: this proves what the server would send. Whether the valve closes is the
firmware's doing; ``test_firmware_*`` below read its source, they do not run it on a device.
"""

from __future__ import annotations

import ast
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


class _Stalls(_FakeMQTT):
    """A broker that stops answering at one step."""

    at = "connect"

    async def _maybe(self, step):
        if step == self.at:
            await asyncio.Event().wait()

    async def __aenter__(self):
        await self._maybe("connect")
        return self

    async def publish(self, topic, message, qos=0):
        await super().publish(topic, message, qos)
        await self._maybe("publish")

    async def __aexit__(self, *_exc):
        if self.at == "disconnect":
            raise ConnectionError("the broker went away after its PUBACK")
        return False


async def _send_by(act, command, seconds: float):
    return await act.send_mqtt_command(
        "valve-a",
        command,
        {"duration_sec": 60} if act._to_firmware_wire(command, {})[0] != "CLOSE" else {},
        command_id="cmd_t1",
        tenant_id=TENANT,
        field_id="field-9",
        publish_by=asyncio.get_running_loop().time() + seconds,
    )


@pytest.mark.parametrize(
    ("step", "outcome", "handed_over"),
    [("connect", False, 0), ("publish", None, 1), ("disconnect", True, 1)],
)
async def test_publisher_says_whether_an_open_may_have_reached_the_broker(
    act, broker, monkeypatch, step, outcome, handed_over
):
    """False only when nothing was handed over; None when it was and no confirmation came."""
    monkeypatch.setattr(act, "MQTTClient", type("_S", (_Stalls,), {"at": step}))
    assert await asyncio.wait_for(_send_by(act, "open_valve", 0.2), timeout=2) is outcome
    assert len(broker) == handed_over


async def test_an_open_is_not_published_after_its_window_and_a_close_always_is(act, broker):
    """The hold on the next OPEN counts from the end of this window, so it must be real."""
    assert await _send_by(act, "open_valve", -0.01) is False
    assert broker == []
    assert await _send_by(act, "close_valve", -3600) is True
    assert [json.loads(raw)["cmd"] for _t, raw in broker] == ["CLOSE"]


def test_an_unknown_outcome_stays_queued_and_only_a_known_failure_is_failed(act):
    after = act.cd.state_after_publish
    assert [after(sent, "real") for sent in (True, False, None)] == [
        "published",
        "publish_failed",
        "queued",
    ]


def test_sql_strips_exactly_what_python_strips(act):
    """One canonical form: SQL ``btrim`` strips only the characters it is given."""
    from shared.actuation_killswitch import STRIPPED_CHARS

    every_space = {chr(i) for i in range(sys.maxunicode + 1) if chr(i).isspace()}
    assert set(STRIPPED_CHARS) == every_space
    assert act._canonical_command(f"{STRIPPED_CHARS}Open_Valve{STRIPPED_CHARS}") == "open_valve"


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


# ── 4. a rule's payload, as text or as a mapping ────────────────────────────────
@pytest.mark.parametrize(
    ("raw", "payload"),
    [
        ('{"duration_sec": 600}', {"duration_sec": 600}),
        ({"duration_sec": 600}, {"duration_sec": 600}),
        (None, {}),
        ("[1, 2]", None),
        ("not json", None),
    ],
)
def test_a_rule_payload_is_decoded_or_refused(act, raw, payload):
    assert act._rule_action_payload(raw) == payload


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


def test_a_close_bypasses_liveness_and_nothing_else(act):
    """M10: every refusal of the device gate, by what it says about the device."""
    from datetime import UTC, datetime, timedelta

    now = datetime.now(UTC)
    ok = {
        "tenant_id": TENANT,
        "type": "actuator",
        "field_id": "f1",
        "status": "online",
        "last_seen_at": now,
    }
    identity = {
        "device_not_found": None,
        "device_tenant_mismatch": {**ok, "tenant_id": "other"},
        "device_not_actuator": {**ok, "type": "camera"},
        "device_field_mismatch": {**ok, "field_id": "f2"},
    }
    liveness = {
        "device_not_online": {**ok, "status": "offline"},
        "device_last_seen_missing": {**ok, "last_seen_at": None},
        "device_telemetry_stale": {**ok, "last_seen_at": now - timedelta(days=1)},
    }
    for reasons, bypassed in ((identity, False), (liveness, True)):
        for reason, record in reasons.items():
            got = act._device_dispatch_gate(
                record, tenant_id=TENANT, field_id="f1", now=now, stale_seconds=60
            )
            assert got == (False, reason)
            assert act._close_bypass_reason(reason) is bypassed, reason
    # An offline device of another tenant is refused for its tenant, not for being offline.
    foreign = {**ok, "tenant_id": "other", "status": "offline"}
    assert act._device_dispatch_gate(
        foreign, tenant_id=TENANT, field_id=None, now=now, stale_seconds=60
    ) == (False, "device_tenant_mismatch")


# ── F1: `sahool.actuator.dispatch.requested` carries no command; any consumer must use the rule ──
_DISPATCH_SUBJECT = "sahool.actuator.dispatch.requested"
_SUBJECT_PRODUCER = "services/sahool-platform/api/phase_runtime_workers.py"
#: Names the subject without consuming it to act: the JetStream stream definition (``sahool.>``
#: is what the stream stores, not a subscription that moves a device).
_SUBJECT_NON_CONSUMERS = {"shared/nats_stream_contract.py"}


def _covers(pattern: str, subject: str = _DISPATCH_SUBJECT) -> bool:
    """NATS matching: ``*`` is one token, a final ``>`` is one or more."""
    want, have = pattern.split("."), subject.split(".")
    for i, token in enumerate(want):
        if token == ">":
            return i == len(want) - 1 and len(have) > i
        if i >= len(have) or token not in ("*", have[i]):
            return False
    return len(want) == len(have)


def _folded(node: ast.AST, names: dict[str, str]) -> str | None:
    """The string an expression spells: literals, ``+``, f-strings and names bound to a string.

    A part that cannot be read becomes ``*``: a subject built around it may be the one pinned.
    """
    if isinstance(node, ast.Constant):
        return node.value if isinstance(node.value, str) else None
    if isinstance(node, ast.Name):
        return names.get(node.id)
    if isinstance(node, ast.BinOp) and isinstance(node.op, ast.Add):
        left, right = _folded(node.left, names), _folded(node.right, names)
        return None if left is None and right is None else (left or "*") + (right or "*")
    if isinstance(node, ast.JoinedStr):
        return "".join(
            (_folded(v.value, names) or "*")
            if isinstance(v, ast.FormattedValue)
            else str(getattr(v, "value", ""))
            for v in node.values
        )
    return None


def _subjects_covering_dispatch(source: str) -> set[str]:
    """Every subject this module spells that a dispatch message would match.

    A pattern made of wildcards alone (``>``) is also an ordinary operator string, so it counts
    only inside a ``subscribe`` call or a ``subject``/``subjects``/``filter_subject`` argument.
    """
    tree = ast.parse(source)
    names: dict[str, str] = {}
    for node in ast.walk(tree):
        if isinstance(node, ast.Assign) and (text := _folded(node.value, names)) is not None:
            names.update({t.id: text for t in node.targets if isinstance(t, ast.Name)})
    found, listening = set(), set()
    for node in ast.walk(tree):
        if isinstance(node, ast.Call):
            called = getattr(node.func, "attr", getattr(node.func, "id", ""))
            args = [*node.args] if "subscribe" in called else []
            args += [k.value for k in node.keywords if "subject" in (k.arg or "")]
            listening |= {text for a in args for n in ast.walk(a) if (text := _folded(n, names))}
        text = _folded(node, names)
        if text and set(text) - set("*>.") and _covers(text):
            found.add(text)
    return found | {text for text in listening if _covers(text)}


@pytest.mark.parametrize(
    "consumer",
    [
        'await nc.subscribe("sahool.actuator.dispatch.requested", cb=cb)',
        "await nc.subscribe('sahool.actuator.dispatch.requested')",
        'await nc.subscribe("sahool.actuator." + "dispatch.requested")',
        'P = "sahool.actuator"\nnc.subscribe(P + ".dispatch.requested")',
        'nc.subscribe(f"sahool.{domain}.dispatch.requested")',
        'nc.subscribe("sahool.*.dispatch.requested")',
        "nc.subscribe('sahool.actuator.>')",
        "js.pull_subscribe('sahool.>', durable='d')",
        "nc.subscribe('*.*.*.requested')",
        "nc.subscribe('>')",
        "ConsumerConfig(filter_subject='>')",
        "ConsumerConfig(filter_subjects=['a.b', '*.>'])",
    ],
)
def test_the_subject_pin_sees_every_spelling(consumer):
    assert _subjects_covering_dispatch(consumer)


@pytest.mark.parametrize(
    "innocent",
    [
        "matched = op == '>' and value > 1",
        "nc.subscribe('sahool.actuator.receipt.>')",
        "nc.subscribe('sahool.actuator.*')",
        "nc.subscribe('sahool.actuator.dispatch.requested.dlq')",
        "'prose about sahool.actuator.dispatch.requested and what it carries'",
    ],
)
def test_the_subject_pin_does_not_fire_on_other_subjects(innocent):
    assert _subjects_covering_dispatch(innocent) == set()


def test_no_consumer_of_the_dispatch_subject_bypasses_the_duration_rule():
    """The message names a command id, protocol and target, not the command or its duration.

    Nothing consumes it today. A consumer added later would have to read the command from the
    dispatch row and publish it: it must then go through the duration rule. This pins that: any
    production module that spells the subject, or a wildcard that covers it, other than its
    producer must call ``open_duration_refusal``, ``_to_firmware_wire`` or ``send_mqtt_command``.
    Limit: a subject read from configuration or built at run time is not visible to it.
    """
    offenders, scanned = {}, 0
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
        scanned += 1
        if "sahool" not in text and "subscribe" not in text and "subject" not in text:
            continue
        named = _subjects_covering_dispatch(text)
        if named and not any(
            k in text for k in ("open_duration_refusal", "_to_firmware_wire", "send_mqtt_command")
        ):
            offenders[rel] = sorted(named)
    assert scanned > 100, "the scan lost its tree"
    for known in (_SUBJECT_PRODUCER, *_SUBJECT_NON_CONSUMERS):
        text = (ROOT / known).read_text(encoding="utf-8")
        assert _subjects_covering_dispatch(text), f"the scan no longer sees {known}"
    assert offenders == {}, f"consume {_DISPATCH_SUBJECT} without the duration rule: {offenders}"


def test_the_dispatch_subject_still_carries_no_command():
    """If the producer starts sending the command itself, this pin must be revisited."""
    src = (ROOT / _SUBJECT_PRODUCER).read_text(encoding="utf-8")
    block = src.split(f'"{_DISPATCH_SUBJECT}"', 1)[1].split("}", 1)[0]
    keys = set(re.findall(r'"(\w+)":', block))
    assert keys == {"command_id", "protocol", "target_id"}, keys


# ── N4: the recorded command is bound to the claimed request's plan ──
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
