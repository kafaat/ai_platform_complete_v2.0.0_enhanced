#!/usr/bin/env python3
"""Actuator command delivery state (v238): queued -> published -> device_acked | device_rejected
| expired, driven only by a signed device ack naming the command id.

Before this change a command row said ``sent`` once the *broker* accepted the QoS 1 publish;
nothing distinguished "dispatched" from "the device applied it", the wire carried no id for
manual/rule commands, and an ack (mesh broadcast, no id) could not be correlated at all.

Every test runs the real function. The pure state machine is tested directly; the ack handler
and HTTP handlers run against a dict-backed fake table that mimics RLS (rows of another tenant are
invisible under the tenant context) and the v238 transition trigger.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import re
import secrets
import sys
import types
from datetime import UTC, datetime, timedelta
from pathlib import Path

import httpx
import pytest

pytestmark = [pytest.mark.unit, pytest.mark.security]

SERVICE = Path(__file__).resolve().parent
ROOT = SERVICE.parents[1]
TENANT = "11111111-1111-1111-1111-111111111111"
OTHER_TENANT = "22222222-2222-2222-2222-222222222222"
SECRET = "s" * 32  # legacy v1 shared secret (ACTUATOR_LEGACY_V1_DEVICES only)
MASTER = "unit-test-master-NOT-FOR-PRODUCTION-0123456789"  # R-C2 v2 master (test only)


def _load_cd():
    spec = importlib.util.spec_from_file_location(
        "command_delivery_under_test", SERVICE / "command_delivery.py"
    )
    mod = importlib.util.module_from_spec(spec)
    sys.modules[spec.name] = mod  # dataclasses resolve annotations through sys.modules
    spec.loader.exec_module(mod)
    return mod


cd = _load_cd()
cs = sys.modules["cmd_signing_v2"]  # imported by command_delivery
NOW = datetime(2026, 11, 3, 8, 0, tzinfo=UTC)


# ══ state machine ════════════════════════════════════════════════════════════
@pytest.mark.parametrize(
    ("current", "target", "cause"),
    [
        (cd.QUEUED, cd.PUBLISHED, cd.CAUSE_PUBLISH),
        (cd.QUEUED, cd.SIMULATED, cd.CAUSE_PUBLISH),
        (cd.QUEUED, cd.PUBLISH_FAILED, cd.CAUSE_PUBLISH),
        (cd.QUEUED, cd.EXPIRED, cd.CAUSE_EXPIRY),
        (cd.PUBLISHED, cd.DEVICE_ACKED, cd.CAUSE_DEVICE_ACK),
        (cd.PUBLISHED, cd.DEVICE_REJECTED, cd.CAUSE_DEVICE_ACK),
        (cd.PUBLISHED, cd.EXPIRED, cd.CAUSE_EXPIRY),
    ],
)
def test_every_legal_edge_is_accepted(current, target, cause):
    assert cd.transition(current, target, cause=cause) == target


@pytest.mark.parametrize(
    ("current", "target"),
    [
        (cd.QUEUED, cd.DEVICE_ACKED),  # skipping publish
        (cd.PUBLISHED, cd.PUBLISHED),
        (cd.PUBLISHED, cd.QUEUED),
        (cd.DEVICE_ACKED, cd.EXPIRED),
        (cd.DEVICE_ACKED, cd.DEVICE_REJECTED),
        (cd.DEVICE_REJECTED, cd.DEVICE_ACKED),
        (cd.EXPIRED, cd.DEVICE_ACKED),  # late ack cannot resurrect
        (cd.SIMULATED, cd.DEVICE_ACKED),  # simulation never claims a device ack
        (cd.PUBLISH_FAILED, cd.DEVICE_ACKED),
        (None, cd.DEVICE_ACKED),  # legacy/untracked row
    ],
)
def test_illegal_transitions_are_refused(current, target):
    with pytest.raises(cd.IllegalDeliveryTransition, match="illegal_transition"):
        cd.transition(current, target, cause=cd.CAUSE_DEVICE_ACK)


def test_only_a_device_ack_can_reach_device_acked():
    for cause in (cd.CAUSE_PUBLISH, cd.CAUSE_EXPIRY):
        with pytest.raises(cd.IllegalDeliveryTransition, match="illegal_cause"):
            cd.transition(cd.PUBLISHED, cd.DEVICE_ACKED, cause=cause)
    with pytest.raises(cd.IllegalDeliveryTransition, match="illegal_cause"):
        cd.transition(cd.PUBLISHED, cd.EXPIRED, cause=cd.CAUSE_DEVICE_ACK)


def test_publish_outcome_is_honest_about_simulation_and_failure():
    assert cd.state_after_publish(True, "real") == cd.PUBLISHED
    assert cd.state_after_publish(True, "simulation") == cd.SIMULATED
    assert cd.state_after_publish(False, "real") == cd.PUBLISH_FAILED
    assert cd.state_after_publish(False, "disabled") == cd.PUBLISH_FAILED


@pytest.mark.parametrize(
    ("raw", "expected"),
    [
        (None, 120.0),
        ("", 120.0),
        ("abc", 120.0),
        ("nan", 120.0),
        ("0", 5.0),
        ("-30", 5.0),
        ("45", 45.0),
        ("999999", 3600.0),
        ("inf", 3600.0),
    ],
)
def test_ack_timeout_is_bounded(raw, expected):
    assert cd.resolve_ack_timeout(raw) == expected


def test_a_pending_command_past_its_deadline_reads_expired():
    row = {"delivery_state": cd.PUBLISHED, "ack_deadline": NOW}
    assert cd.effective_state(row, NOW) == cd.PUBLISHED
    assert cd.effective_state(row, NOW + timedelta(seconds=1)) == cd.EXPIRED
    acked = {"delivery_state": cd.DEVICE_ACKED, "ack_deadline": NOW}
    assert cd.effective_state(acked, NOW + timedelta(days=1)) == cd.DEVICE_ACKED
    assert cd.effective_state({"delivery_state": None}, NOW) == cd.UNTRACKED


def test_ack_topic_carries_a_uuid_tenant_and_a_device():
    assert cd.parse_ack_topic(f"sahool/{TENANT}/actuator/valve-a/ack") == (TENANT, "valve-a")
    for bad in (
        "sahool/default/actuator/valve-a/ack",  # firmware default tenant is not a UUID
        f"sahool/{TENANT}/actuator//ack",
        f"sahool/{TENANT}/actuator/valve-a/command",
        "sahool/actuator/valve-a/ack",
    ):
        assert cd.parse_ack_topic(bad) is None, bad


# ══ ack evaluation ═══════════════════════════════════════════════════════════
# The state-machine cases below use **legacy v1** acks, so they evaluate with the device
# allowlisted (``legacy_v1=True``) — the only way a v1 ack is still accepted (R-C2). The runtime
# section further down uses v2 acks signed with the derived per-device key.
def _ack(command_id="cmd_1", device="valve-a", result="applied", *, secret=SECRET, sig=None):
    body = {"id": command_id, "device": device, "result": result, "status": "ON"}
    body["sig"] = sig if sig is not None else cd.ack_signature(secret, command_id, device, result)
    return body


def _ack_v2(
    command_id="cmd_1", device="valve-a", result="applied", *, tenant=TENANT, master=MASTER, ctr=1
):
    key = cs.derive_device_key(master, tenant, device)
    return {
        "v": 2,
        "id": command_id,
        "tenant": tenant,
        "device": device,
        "result": result,
        "ctr": ctr,
        "status": "ON",
        "sig": cs.sign_ack(key, tenant, device, command_id, result, ctr),
    }


def _record(state=cd.PUBLISHED, *, tenant=TENANT, device="valve-a", deadline=None):
    return {
        "tenant_id": tenant,
        "device_id": device,
        "command_id": "cmd_1",
        "delivery_state": state,
        "ack_deadline": deadline or NOW + timedelta(minutes=2),
    }


def _evaluate(
    record, ack, *, tenant=TENANT, device="valve-a", secret=SECRET, now=NOW, legacy_v1=True
):
    return cd.evaluate_ack(
        record,
        ack,
        topic_tenant=tenant,
        topic_device=device,
        secret=secret,
        now=now,
        legacy_v1=legacy_v1,
    )


def test_a_v1_ack_from_a_device_not_on_the_legacy_allowlist_is_refused():
    d = _evaluate(_record(), _ack(), legacy_v1=False)
    assert (d.accepted, d.reason, d.target) == (False, "legacy_v1_ack_not_allowed", None)


def test_a_signed_ack_for_a_published_command_is_accepted():
    d = _evaluate(_record(), _ack())
    assert (d.accepted, d.target) == (True, cd.DEVICE_ACKED)
    d = _evaluate(_record(), _ack(result="unknown_command"))
    assert (d.accepted, d.target) == (True, cd.DEVICE_REJECTED)


@pytest.mark.parametrize(
    ("ack", "reason"),
    [
        ("not-json-object", "malformed_ack"),
        ({"device": "valve-a", "result": "applied"}, "ack_without_command_id"),
        (_ack(device="valve-b"), "ack_device_does_not_match_topic"),
        (_ack(result="done"), "unknown_ack_result:done"),
        (_ack(sig="0" * 64), "bad_ack_signature"),
        (_ack(sig="أ" * 64), "bad_ack_signature"),
        (_ack(secret="x" * 32), "bad_ack_signature"),
        ({**_ack(), "sig": None}, "bad_ack_signature"),
    ],
)
def test_malformed_or_unsigned_acks_are_refused(ack, reason):
    d = _evaluate(_record(), ack)
    assert (d.accepted, d.reason, d.target) == (False, reason, None)


def test_without_a_signing_secret_no_ack_is_trusted():
    d = _evaluate(_record(), _ack(), secret="")
    assert (d.accepted, d.reason) == (False, "ack_signing_secret_unset")


def test_an_ack_for_an_unknown_or_other_tenant_command_is_refused():
    # Under the topic tenant's RLS context another tenant's command is simply not found.
    assert _evaluate(None, _ack()).reason == "unknown_command"
    # Defence in depth if a row of another tenant ever reached the evaluator.
    d = _evaluate(_record(tenant=OTHER_TENANT), _ack())
    assert (d.accepted, d.reason, d.target) == (False, "tenant_mismatch", None)


def test_an_ack_from_another_device_cannot_ack_this_command():
    ack = _ack(device="valve-b")
    d = _evaluate(_record(device="valve-a"), ack, device="valve-b")
    assert (d.accepted, d.reason) == (False, "ack_device_does_not_match_command")


def test_a_valid_signature_for_another_command_cannot_advance_the_row():
    decision = _evaluate(_record(), _ack(command_id="cmd_2"))
    assert (decision.accepted, decision.reason, decision.target) == (
        False,
        "ack_command_id_mismatch",
        None,
    )


def test_a_late_ack_does_not_ack_and_materialises_expiry():
    late = NOW + timedelta(minutes=3)
    d = _evaluate(_record(deadline=NOW), _ack(), now=late)
    assert (d.accepted, d.reason, d.target) == (False, "ack_after_expiry", cd.EXPIRED)


def test_a_second_ack_cannot_rewrite_a_terminal_state():
    d = _evaluate(_record(state=cd.DEVICE_REJECTED), _ack())
    assert d.accepted is False and d.reason.startswith("illegal_transition:device_rejected")
    d = _evaluate(_record(state=cd.SIMULATED), _ack())
    assert d.accepted is False and d.reason.startswith("illegal_transition:simulated")


def test_an_ack_before_the_publish_write_is_retryable_not_accepted():
    d = _evaluate(_record(state=cd.QUEUED), _ack())
    assert (d.accepted, d.reason, d.target) == (False, "not_yet_published", None)


# ══ W-WATER-03: a replay refusal must not negate an earlier possible effect ══════
def test_a_replay_refusal_after_a_lost_applied_ack_does_not_finalize_the_command():
    """Lost first ack + redelivered copy: the device ran the OPEN, then refuses the copy.

    Drives the firmware's reference verifier for the device side and the real evaluator for
    the platform side. Before the fix the signed ``rejected`` moved the command to terminal
    ``device_rejected`` and the original ``applied`` ack, arriving late, was refused as
    ``illegal_transition:device_rejected->device_acked``.
    """
    key = cs.derive_device_key(MASTER, TENANT, "valve-a")
    device = cs.DeviceState(tenant=TENANT, device="valve-a", field="field-9", key_hex=key)
    iat = int(NOW.timestamp() * 1000)
    wire = cs.build_command(
        key,
        tenant=TENANT,
        device="valve-a",
        field="field-9",
        command_id="cmd_1",
        cmd="OPEN",
        payload={},
        duration_ms=60_000,
        iat=iat,
        exp=iat + 120_000,
        ctr=iat * 1000,
    )
    assert cs.reference_apply(device, wire, time_synced=True, now_ms=iat) == cs.ACCEPT
    # ... its "applied" ack is lost (QoS 0); the broker redelivers the same command:
    assert cs.reference_apply(device, wire, time_synced=True, now_ms=iat + 1) == cs.REJ_REPLAY

    record = _record()
    rejected = cd.evaluate_ack(
        record,
        _ack_v2(result="rejected", ctr=wire["ctr"]),
        topic_tenant=TENANT,
        topic_device="valve-a",
        now=NOW,
        device_key=key,
    )
    assert (rejected.accepted, rejected.reason, rejected.target) == (
        False,
        cd.UNRESOLVED_ACK_REASON,
        None,
    )
    # Nothing was persisted, so the row is still published and the late original ack lands.
    applied = cd.evaluate_ack(
        record,
        _ack_v2(result="applied", ctr=wire["ctr"]),
        topic_tenant=TENANT,
        topic_device="valve-a",
        now=NOW + timedelta(seconds=30),
        device_key=key,
    )
    assert (applied.accepted, applied.target) == (True, cd.DEVICE_ACKED)


def test_an_unresolved_refusal_still_respects_expiry_and_terminal_states():
    late = NOW + timedelta(minutes=3)
    d = _evaluate(_record(deadline=NOW), _ack(result="rejected"), now=late)
    assert (d.accepted, d.reason, d.target) == (False, "ack_after_expiry", cd.EXPIRED)
    d = _evaluate(_record(state=cd.QUEUED), _ack(result="rejected"))
    assert (d.accepted, d.reason, d.target) == (False, "not_yet_published", None)
    for state in (cd.DEVICE_ACKED, cd.SIMULATED, cd.EXPIRED, cd.PUBLISH_FAILED):
        d = _evaluate(_record(state=state), _ack(result="rejected"))
        assert (d.accepted, d.target) == (False, None), state
        assert d.reason == f"illegal_transition:{state}->unresolved"


def test_a_row_settled_as_rejected_before_the_fix_still_recognises_its_redelivery():
    record = {**_record(state=cd.DEVICE_REJECTED), "delivery_reason": "rejected"}
    d = _evaluate(record, _ack(result="rejected"))
    assert (d.accepted, d.reason, d.target) == (True, "already_recorded", None)


def test_unknown_command_is_still_a_terminal_rejection():
    # The device does not know the command at all: it cannot have run it.
    d = _evaluate(_record(), _ack(result="unknown_command"))
    assert (d.accepted, d.reason, d.target) == (True, "unknown_command", cd.DEVICE_REJECTED)


def test_the_firmware_signs_and_publishes_the_ack_the_platform_verifies():
    """Wire contract (v2): firmware ack message and topic match cmd_signing_v2/parse_ack_topic."""
    src = (ROOT / "firmware/esp32_mesh_gateway/esp32_mesh_gateway.ino").read_text("utf-8")
    header = (ROOT / "firmware/esp32_mesh_gateway/cmd_auth_v2.h").read_text("utf-8")
    assert '"v2ack|%s|%s|%s|%s|%llu", tenant, device, id, result' in header
    assert "cmdauth::sign_ack_hex(g_cfg, cmdId, result, ctr, sig)" in src
    assert '"sahool/") + g_cfg.tenant + "/actuator/" + g_cfg.device + "/ack"' in src
    for field in ("v", "id", "tenant", "device", "result", "ctr", "sig"):
        assert f'ack["{field}"] =' in src, field
    assert set(re.findall(r'publishDeviceAck\(m\.id, "(\w+)"', src)) == {"applied", "rejected"}
    assert {"applied", "rejected"} <= set(cd.ACK_RESULTS)
    # The firmware signs "rejected" for REJ_REPLAY and REJ_EXPIRED alike, so it cannot settle
    # the outcome (W-WATER-03). If the firmware ever splits them, revisit ACK_RESULTS.
    assert re.search(
        r"r == cmdauth::REJ_REPLAY \|\| r == cmdauth::REJ_EXPIRED\)\s*\{\s*"
        r'publishDeviceAck\(m\.id, "rejected"',
        src,
    )
    assert cd.ACK_RESULTS["rejected"] is None


# ══ runtime: dict-backed fake device_commands_log with RLS + v238 trigger ═══════════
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
    monkeypatch.setenv("ACTUATOR_MODE", "simulation")
    monkeypatch.setenv("CMD_HMAC_MASTER_KEY", MASTER)
    monkeypatch.delenv("CMD_HMAC_SECRET", raising=False)
    monkeypatch.delenv("ACTUATOR_LEGACY_V1_DEVICES", raising=False)
    monkeypatch.syspath_prepend(str(SERVICE))
    monkeypatch.syspath_prepend(str(ROOT))
    names = (
        "actuator_runtime",
        "routers",
        "routers.commands",
        "command_delivery",
        "cmd_signing_v2",
    )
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
        monkeypatch.setattr(mod, "_ACK_NOT_YET_PUBLISHED_DELAY_SECONDS", 0, raising=False)
        yield mod
    finally:
        for name in names:
            sys.modules.pop(name, None)
        for name, value in saved.items():
            if value is not None:
                sys.modules[name] = value
        for name in stubbed:
            sys.modules.pop(name, None)


_ALLOWED = {
    ("queued", "published"),
    ("queued", "simulated"),
    ("queued", "publish_failed"),
    ("queued", "expired"),
    ("published", "device_acked"),
    ("published", "device_rejected"),
    ("published", "expired"),
}


class _Table:
    """device_commands_log rows; enforces tenant visibility and the v238 trigger edges."""

    def __init__(self) -> None:
        self.rows: list[dict] = []

    def visible(self, tenant):
        return [r for r in self.rows if tenant is not None and r["tenant_id"] == tenant]

    def find(self, tenant, command_id):
        return next((r for r in self.visible(tenant) if r["command_id"] == command_id), None)

    def move(self, row, new_state, **cols):
        if (row["delivery_state"], new_state) not in _ALLOWED:
            raise AssertionError(f"trigger: illegal {row['delivery_state']} -> {new_state}")
        row.update(delivery_state=new_state, **cols)


class _Conn:
    def __init__(self, table: _Table) -> None:
        self.t = table
        self.tenant: str | None = None

    def transaction(self, **_options):
        class _Tx:
            async def __aenter__(self):
                return self

            async def __aexit__(self, *_exc):
                return False

        return _Tx()

    async def execute(self, sql, *args):
        now = datetime.now(UTC)
        if sql == "SET LOCAL synchronous_commit = on":
            return "SET"
        if "pg_advisory_xact_lock" in sql:  # case 9: serialises two OPENs to one device
            return "SELECT 1"
        if "set_config('app.current_tenant'" in sql:
            self.tenant = args[0]
            return "SELECT 1"
        if sql.lstrip().startswith("INSERT INTO device_commands_log"):
            if self.tenant != args[0]:
                raise AssertionError("RLS WITH CHECK: insert outside the tenant context")
            if "command_id" not in sql:
                self.t.rows.append({"tenant_id": args[0], "command_id": None, "status": args[5]})
                return "INSERT 0 1"
            cid = args[7]
            if self.t.find(args[0], cid) is not None:
                return "INSERT 0 0"
            self.t.rows.append(
                {
                    "tenant_id": args[0],
                    "rule_id": args[1],
                    "device_id": args[2],
                    "command": args[3],
                    "payload": json.loads(args[4]),
                    "mqtt_topic": args[5],
                    "triggered_by": args[6],
                    "command_id": cid,
                    "status": "queued",
                    "delivery_state": "queued",
                    "queued_at": args[8],
                    "ack_deadline": args[9],
                    "sent_at": args[8],
                }
            )
            return "INSERT 0 1"
        if sql.lstrip().startswith("UPDATE device_commands_log"):
            if "ack_deadline < now()" in sql:  # expire_overdue_commands
                n = 0
                for r in self.t.visible(self.tenant):
                    deadline = r.get("ack_deadline")
                    if r.get("delivery_state") in ("queued", "published") and deadline < now:
                        self.t.move(r, "expired", expired_at=now)
                        n += 1
                return f"UPDATE {n}"
            row = self.t.find(args[0], args[1])
            if row is None:
                return "UPDATE 0"
            if "SET status=$6" in sql:
                if row["delivery_state"] != "queued":
                    return "UPDATE 0"
                self.t.move(
                    row,
                    args[6],
                    status=args[5],
                    published_at=now if args[6] == "published" else None,
                    ack_deadline=args[7],
                )
                return "UPDATE 1"
            target = re.search(r"SET delivery_state = '(\w+)'", sql).group(1)
            stamp = {"device_acked": "device_acked_at", "device_rejected": "device_rejected_at"}
            self.t.move(
                row, target, delivery_reason=args[2], **{stamp.get(target, "expired_at"): now}
            )
            return "UPDATE 1"
        raise AssertionError(f"unexpected SQL: {sql[:80]}")

    async def fetchrow(self, sql, *args):
        if "FROM iot_devices" in sql:
            return {"tenant_id": TENANT, "field_id": "field-9"}
        row = self.t.find(args[0], args[1])
        if row is not None and "AS matches" in sql:
            matches = (
                row["device_id"],
                row["command"],
                row["payload"],
                row["rule_id"],
                row["triggered_by"],
                row["mqtt_topic"],
            ) == (args[2], args[3], json.loads(args[4]), args[5], args[6], args[7])
            return {**row, "matches": matches}
        return dict(row) if row is not None else None

    async def fetch(self, sql, *args):
        return [dict(r) for r in self.t.visible(args[0])][: args[1]]

    async def fetchval(self, sql, *args):
        """Case 9 (`_STILL_OPEN_SQL`): an OPEN on the wire whose duration has not elapsed."""
        if "pg_advisory" in sql or "device_already_open" in sql:
            return None
        if "close_requested_us" in sql:  # the latest CLOSE on record: proved on PostgreSQL
            return None
        if len(args) == 2 and "SELECT EXISTS" in sql:
            return self.t.find(*args) is not None
        tenant, device, opens, closes, command_id = args
        now = datetime.now(UTC)
        for o in self.t.visible(tenant):
            if (
                o.get("device_id") != device
                or o.get("command_id") == command_id
                or str(o.get("command", "")).strip().lower() not in opens
                or o.get("delivery_state") not in ("published", "device_acked", "expired")
                or o.get("published_at") is None
            ):
                continue
            duration = (o.get("payload") or {}).get("duration_sec")
            seconds = min(float(duration), 1800.0) if isinstance(duration, int | float) else 1800.0
            if (o["published_at"] - now).total_seconds() + seconds <= 0:
                continue
            closed = any(
                c.get("device_id") == device
                and str(c.get("command", "")).strip().lower() in closes
                and c.get("status") == "sent"
                and (c.get("published_at") or c.get("sent_at")) >= o["published_at"]
                for c in self.t.visible(tenant)
            )
            if not closed:
                return True
        return False


class _Pool:
    def __init__(self) -> None:
        self.table = _Table()

    def acquire(self):
        table = self.table

        class _Ctx:
            async def __aenter__(self):
                return _Conn(table)

            async def __aexit__(self, *_exc):
                return False

        return _Ctx()


class _FakeMQTT:
    published: list[tuple] = []

    def __init__(self, *_a, **_k):
        pass

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def publish(self, topic, message, qos=0, retain=False):
        type(self).published.append((topic, json.loads(message)))


@pytest.fixture
def wired(act, monkeypatch):
    import routers.commands as router_mod

    pool = _Pool()
    _FakeMQTT.published = []
    monkeypatch.setattr(act, "_pool", pool)
    monkeypatch.setattr(act, "FEATURE_MANUAL_ACTUATOR_COMMANDS", "true")
    monkeypatch.setattr(act, "ACTUATOR_MODE", "real")
    monkeypatch.setattr(act, "MQTTClient", _FakeMQTT)

    async def _clear(*_a, **_k):
        return False, None

    monkeypatch.setattr(router_mod, "is_actuation_halted", _clear)
    return act, router_mod, pool


def _claims(tenant=TENANT):
    return {"tenant_id": tenant, "role": "owner", "sub": "user-1"}


def _send(act, router_mod, device="valve-a", command="open"):
    # ACTUATOR-OPEN-WITHOUT-DURATION-01: فتحٌ بلا مدّة يُرفَض 422 قبل أيّ عمل.
    req = act.CommandRequest(device_id=device, command=command, payload={"duration_sec": 60})
    return asyncio.run(router_mod.send_command(req, _claims()))


def _ack_topic(tenant=TENANT, device="valve-a"):
    return f"sahool/{tenant}/actuator/{device}/ack"


def test_manual_command_is_published_with_its_id_and_reports_published_not_acked(wired):
    act, router_mod, pool = wired
    out = _send(act, router_mod)

    assert out["delivery_state"] == "published" and out["sent"] is True
    ((topic, wire),) = _FakeMQTT.published
    assert topic == "sahool/actuator/valve-a/command"
    assert wire["id"] == out["command_id"], "the wire must carry the id the device acks"
    # R-C2: v2, bound to the token's tenant and the device's registry field.
    assert (wire["v"], wire["tenant"], wire["device"], wire["field"]) == (
        2,
        TENANT,
        "valve-a",
        "field-9",
    )
    row = pool.table.find(TENANT, out["command_id"])
    assert row["delivery_state"] == "published" and row["triggered_by"] == "manual"
    assert row["published_at"] is not None and row["ack_deadline"] > row["published_at"]


@pytest.mark.parametrize("result", ["applied", "unknown_command"])
def test_exact_redelivery_preserves_the_first_accepted_evidence(wired, result):
    act, router_mod, pool = wired
    cid = _send(act, router_mod)["command_id"]
    # v2 acks: the redelivery evidence is protocol-independent, and v1 needs an allowlist (R-C2).
    raw = json.dumps(_ack_v2(command_id=cid, result=result)).encode()
    first = asyncio.run(act.handle_device_ack(_ack_topic(), raw))
    original = dict(pool.table.find(TENANT, cid))
    repeat = asyncio.run(act.handle_device_ack(_ack_topic(), raw))
    assert first.accepted
    assert (repeat.accepted, repeat.reason, repeat.target) == (True, "already_recorded", None)
    assert original == pool.table.find(TENANT, cid)
    other = "rejected" if result != "rejected" else "unknown_command"
    conflict = asyncio.run(
        act.handle_device_ack(_ack_topic(), json.dumps(_ack_v2(cid, result=other)))
    )
    assert not conflict.accepted
    assert original == pool.table.find(TENANT, cid)


def test_a_signed_device_ack_moves_the_command_to_device_acked_and_http_shows_it(wired):
    act, router_mod, pool = wired
    cid = _send(act, router_mod)["command_id"]

    decision = asyncio.run(
        act.handle_device_ack(_ack_topic(), json.dumps(_ack_v2(command_id=cid)).encode())
    )

    assert decision.accepted and decision.target == "device_acked"
    view = asyncio.run(router_mod.get_command(cid, _claims()))
    assert view["delivery_state"] == "device_acked"
    assert view["published_at"] and view["device_acked_at"] and view["expired_at"] is None
    listed = asyncio.run(router_mod.list_commands(50, _claims()))["commands"]
    assert [(c["command_id"], c["delivery_state"]) for c in listed] == [(cid, "device_acked")]


def test_a_replay_refusal_leaves_the_command_published_and_the_late_applied_ack_lands(wired):
    """W-WATER-03 through the runtime handler and the dict-backed v238 table."""
    act, router_mod, pool = wired
    cid = _send(act, router_mod)["command_id"]
    ctr = _FakeMQTT.published[-1][1]["ctr"]

    refusal = json.dumps(_ack_v2(command_id=cid, result="rejected", ctr=ctr)).encode()
    decision = asyncio.run(act.handle_device_ack(_ack_topic(), refusal))
    assert (decision.accepted, decision.reason, decision.target) == (
        False,
        cd.UNRESOLVED_ACK_REASON,
        None,
    )
    row = pool.table.find(TENANT, cid)
    assert row["delivery_state"] == "published" and row.get("device_rejected_at") is None

    applied = json.dumps(_ack_v2(command_id=cid, result="applied", ctr=ctr)).encode()
    decision = asyncio.run(act.handle_device_ack(_ack_topic(), applied))
    assert decision.accepted and decision.target == "device_acked"
    assert pool.table.find(TENANT, cid)["delivery_state"] == "device_acked"


def test_a_cross_tenant_ack_is_refused_logged_and_changes_nothing(wired, caplog):
    act, router_mod, pool = wired
    cid = _send(act, router_mod)["command_id"]  # belongs to TENANT

    caplog.set_level("WARNING", logger="actuator-service")
    # The other tenant's device (same id) signs with its own derived key, on its own topic.
    ack = json.dumps(_ack_v2(command_id=cid, tenant=OTHER_TENANT)).encode()
    decision = asyncio.run(act.handle_device_ack(_ack_topic(tenant=OTHER_TENANT), ack))

    assert (decision.accepted, decision.reason) == (False, "unknown_command")
    assert pool.table.find(TENANT, cid)["delivery_state"] == "published"
    assert any("unknown_command" in r.getMessage() for r in caplog.records)


def test_a_forged_ack_never_reaches_the_database(wired, monkeypatch):
    act, router_mod, pool = wired
    cid = _send(act, router_mod)["command_id"]

    class _NoDB:
        def acquire(self):
            raise AssertionError("an unsigned ack touched the database")

    monkeypatch.setattr(act, "_pool", _NoDB())
    forged = json.dumps(_ack_v2(command_id=cid, master="attacker" * 6)).encode()
    decision = asyncio.run(act.handle_device_ack(_ack_topic(), forged))
    assert (decision.accepted, decision.reason) == (False, "bad_ack_signature")


def test_an_unacked_command_expires_after_its_deadline(wired, monkeypatch):
    act, router_mod, pool = wired
    cid = _send(act, router_mod)["command_id"]
    row = pool.table.find(TENANT, cid)
    row["ack_deadline"] = datetime.now(UTC) - timedelta(seconds=1)

    view = asyncio.run(router_mod.get_command(cid, _claims()))

    assert view["delivery_state"] == "expired" and view["expired_at"]
    assert row["delivery_state"] == "expired", "expiry must be persisted, not only projected"
    late = asyncio.run(
        act.handle_device_ack(_ack_topic(), json.dumps(_ack_v2(command_id=cid)).encode())
    )
    assert late.accepted is False and row["delivery_state"] == "expired"


def test_status_of_another_tenants_command_is_404(wired):
    from fastapi import HTTPException

    act, router_mod, _pool = wired
    cid = _send(act, router_mod)["command_id"]
    with pytest.raises(HTTPException) as exc:
        asyncio.run(router_mod.get_command(cid, _claims(OTHER_TENANT)))
    assert exc.value.status_code == 404


def test_simulation_is_reported_as_simulated_and_cannot_be_acked(wired, monkeypatch):
    act, router_mod, pool = wired
    monkeypatch.setattr(act, "ACTUATOR_MODE", "simulation")
    out = _send(act, router_mod)
    assert out["delivery_state"] == "simulated" and _FakeMQTT.published == []
    decision = asyncio.run(
        act.handle_device_ack(_ack_topic(), json.dumps(_ack_v2(command_id=out["command_id"])))
    )
    assert decision.accepted is False
    assert pool.table.find(TENANT, out["command_id"])["delivery_state"] == "simulated"


def test_a_failed_publish_is_publish_failed(wired, monkeypatch):
    act, router_mod, pool = wired

    class _Down(_FakeMQTT):
        async def __aenter__(self):
            raise OSError("broker down")

    monkeypatch.setattr(act, "MQTTClient", _Down)
    out = _send(act, router_mod)
    assert (out["sent"], out["delivery_state"]) == (False, "publish_failed")


def test_writes_run_under_the_tenant_rls_context(wired):
    """device_commands_log is FORCE RLS: an insert without app.current_tenant is refused
    (v237 removed the no-context escape arm). The fake table raises in that case."""
    act, _router_mod, pool = wired
    asyncio.run(act.log_command(None, "valve-a", "open", {}, "blocked", TENANT))
    assert [r["status"] for r in pool.table.rows] == ["blocked"]


def test_a_v1_ack_moves_a_command_only_for_an_allowlisted_device(wired, monkeypatch):
    """R-C2 transition: unflashed units keep v1 acks only while listed in the allowlist."""
    act, router_mod, pool = wired
    monkeypatch.setenv("CMD_HMAC_SECRET", SECRET)
    cid = _send(act, router_mod)["command_id"]
    v1 = json.dumps(_ack(command_id=cid)).encode()

    refused = asyncio.run(act.handle_device_ack(_ack_topic(), v1))
    assert (refused.accepted, refused.reason) == (False, "legacy_v1_ack_not_allowed")
    assert pool.table.find(TENANT, cid)["delivery_state"] == "published"

    monkeypatch.setenv("ACTUATOR_LEGACY_V1_DEVICES", f"{TENANT}:valve-a")
    accepted = asyncio.run(act.handle_device_ack(_ack_topic(), v1))
    assert accepted.accepted and pool.table.find(TENANT, cid)["delivery_state"] == "device_acked"


# ══ decision dispatch path (W2-07, finding water-1) ══════════════════════════
# run_dispatch_consumer_once published decision-service commands without a device_commands_log
# row, so handle_device_ack found no command for the signed ack and dropped it as
# unknown_command: an automated valve command could never reach device_acked.
_DISPATCH_IDEMPOTENCY_KEY = "exec-req-1:idem"


def _dispatch_item(command="open_valve", *, request_id="exec-req-1", device="valve-a"):
    return {
        "execution_request_id": request_id,
        "target_id": device,
        "requested_at": "2026-11-16T08:00:00+00:00",
        "command_payload": {
            "field_id": "field-9",
            "device_id": device,
            "command": command,
            "idempotency_key": f"{request_id}:idem",
            "payload": {"duration_sec": 60},
        },
    }


def _claim_snapshot(request_id="exec-req-1", **overrides):
    return {
        "accepted": True,
        "authoritative": True,
        "persisted": True,
        "execution_request_id": request_id,
        "replay": False,
        "claim_age_s": 0.0,
        "later_close_requested_at": None,
        "plan_window_remaining_s": None,
        **overrides,
    }


def _run_dispatch(
    act,
    monkeypatch,
    *,
    command="open_valve",
    water_preopen=None,
    item=None,
    extra_items=(),
    late_closes=(),
    expected=1,
    claim_body=None,
    claim_outcomes=(),
    claims=None,
    recovery=False,
    device_validation=None,
    kill_switch=None,
):
    """One consumer cycle over a queued or recovered decision request."""
    item = item or _dispatch_item(command)
    if recovery:
        item = {**item, "claimed_at": item["requested_at"]}
    feed_reads = 0
    claimed = {item["execution_request_id"]} if recovery else set()
    claim_replies = iter(claim_outcomes)
    receipts: list[dict] = []

    class _Resp:
        def __init__(self, status_code, body=None):
            self.status_code = status_code
            self._body = body or {}

        def json(self):
            return self._body

    async def decision(_client, method, path, _tenant, json_body=None):
        nonlocal feed_reads
        if method == "GET":
            if "recovery" in path:
                return _Resp(200, {"items": [item] if recovery else []})
            feed_reads += 1
            items = [item, *extra_items] if not recovery else list(extra_items)
            if feed_reads > 1:
                items.extend(late_closes)
            return _Resp(200, {"items": items})
        if path.endswith("/receipt"):
            receipts.append(json_body)
            return _Resp(200)
        if claims is not None:
            claims.append((path, json_body))
        request_id = path.split("/")[-2]
        replay = request_id in claimed
        result = next(claim_replies, None)
        if result is None:
            result = (200, _claim_snapshot(request_id, **{"replay": replay, **(claim_body or {})}))
        if result[0] == 200:
            claimed.add(request_id)
        return _Resp(*result)

    async def device_ok(_tenant, _device, field_id, _command=None):
        return True, "ok", field_id

    async def clear(*_a, **_k):
        return False, None

    async def allow_water(_client, **_binding):
        return None

    monkeypatch.setattr(act, "_decision_request", decision)
    monkeypatch.setattr(act, "_validate_dispatch_device", device_validation or device_ok)
    monkeypatch.setattr(act, "_water_preopen_blocker", water_preopen or allow_water)
    monkeypatch.setattr(act, "is_actuation_halted", kill_switch or clear)
    monkeypatch.setattr(act, "ACTUATOR_DELIVERY_TOKEN_KEY", "unit-test-delivery-key")
    processed = asyncio.run(act.run_dispatch_consumer_once(None, TENANT, allowlist={"low"}))
    assert processed == expected, f"unexpected decision receipts: {receipts}"
    return receipts, [wire["id"] for _topic, wire in _FakeMQTT.published]


@pytest.mark.asyncio
async def test_configured_uuid_aliases_share_one_authenticated_dispatch_tenant(wired, monkeypatch):
    from shared.security.service_tenant_assertion import verify_tenant_assertion

    act, _, pool = wired
    canonical = "abcdef01-2345-6789-abcd-ef0123456789"
    mixed = "AbCdEf01-2345-6789-aBcD-Ef0123456789"
    configured = f"DevLabel, {canonical.upper()}, {OTHER_TENANT}, {mixed},,{canonical},DevLabel"
    assert act._dispatch_tenants(configured) == ["DevLabel", canonical, OTHER_TENANT]
    (tenant,) = act._dispatch_tenants(f"{canonical.upper()}, {mixed}")

    item = _dispatch_item()
    item["dispatch_authorization_id"] = "owner-authorization"
    claim_bodies = []
    receipts = []
    water_subjects = []
    registry_subjects = []
    token = secrets.token_urlsafe(32)
    key = secrets.token_urlsafe(32)
    monkeypatch.setattr(act, "DECISION_SERVICE_URL", "http://decision-owner.test")
    monkeypatch.setattr(act, "DECISION_SERVICE_TOKEN", token)
    monkeypatch.setattr(act, "ACTUATOR_DELIVERY_TOKEN_KEY", secrets.token_urlsafe(32))
    monkeypatch.setenv("ACTUATOR_WATER_ASSERTION_KEY", key)
    monkeypatch.setenv("ACTUATOR_WATER_ASSERTION_KEY_ID", "test-key")
    monkeypatch.setenv("ACTUATOR_WATER_PLATFORM_URL", "http://water-owner.test")

    async def clear(*_args, **_kwargs):
        return False, None

    registry_fallback = _Conn.fetchrow

    async def registry(conn, sql, *args):
        if "FROM iot_devices" not in sql:
            return await registry_fallback(conn, sql, *args)
        registry_subjects.append(conn.tenant)
        assert args == ("valve-a",)
        return {
            "device_id": "valve-a",
            "tenant_id": canonical,
            "type": "actuator",
            "field_id": "field-9",
            "status": "online",
            "last_seen_at": datetime.now(UTC),
        }

    monkeypatch.setattr(act, "is_actuation_halted", clear)
    monkeypatch.setattr(_Conn, "fetchrow", registry)

    def owners(request: httpx.Request) -> httpx.Response:
        if request.url.host == "water-owner.test":
            verify_tenant_assertion(
                request.headers["X-Tenant-Assertion"],
                {"test-key": key},
                "actuator-service",
                canonical,
                expected_method="GET",
                expected_path=request.url.raw_path.decode("ascii"),
                expected_request_id=request.headers["X-Request-Id"],
            )
            water_subjects.append(request.url.params["tenant_id"])
            return httpx.Response(
                200,
                json={
                    "field_id": "field-9",
                    "tenant_id": canonical,
                    "duration_ms": 60000,
                    "device_id": "valve-a",
                    "execution_request_id": item["execution_request_id"],
                    "dispatch_authorization_id": item["dispatch_authorization_id"],
                    "allowed": True,
                    "reason": None,
                },
            )
        assert request.url.host == "decision-owner.test"
        assert request.headers["Authorization"] == f"Bearer {token}"
        assert request.headers["X-Tenant-Id"] == canonical
        if request.method == "GET":
            items = [] if request.url.path.endswith("/recovery") else [item]
            return httpx.Response(200, json={"items": items})
        body = json.loads(request.content)
        assert body["delivery_token"] == act._delivery_token(
            canonical, item["execution_request_id"]
        )
        if request.url.path.endswith("/claim"):
            claim_bodies.append(body)
            return httpx.Response(
                200,
                json=_claim_snapshot(
                    replay=len(claim_bodies) > 1,
                    dispatch_authorization_id=item["dispatch_authorization_id"],
                ),
            )
        assert request.url.path.endswith("/receipt")
        receipts.append(body)
        return httpx.Response(200)

    async with httpx.AsyncClient(transport=httpx.MockTransport(owners)) as client:
        assert await act.run_dispatch_consumer_once(client, tenant, allowlist={"low"}) == 1
    assert registry_subjects == [canonical]
    assert water_subjects == [canonical, canonical]
    assert len(claim_bodies) == 2
    assert [receipt["receipt_status"] for receipt in receipts] == ["accepted"]
    assert pool.table.find(canonical, _DISPATCH_IDEMPOTENCY_KEY)["delivery_state"] == "published"
    assert [wire["id"] for _, wire in _FakeMQTT.published] == [_DISPATCH_IDEMPOTENCY_KEY]


def test_a_signed_ack_of_a_dispatched_command_moves_it_to_device_acked(wired, monkeypatch):
    act, _router_mod, pool = wired
    states_at_publish: list[str | None] = []

    class _Observing(_FakeMQTT):
        async def publish(self, topic, message, qos=0, retain=False):
            row = pool.table.find(TENANT, json.loads(message)["id"])
            states_at_publish.append(row["delivery_state"] if row else None)
            await super().publish(topic, message, qos=qos, retain=retain)

    monkeypatch.setattr(act, "MQTTClient", _Observing)
    receipts, wire_ids = _run_dispatch(act, monkeypatch)

    assert [r["receipt_status"] for r in receipts] == ["accepted"], f"receipts: {receipts}"
    assert wire_ids == [_DISPATCH_IDEMPOTENCY_KEY], f"wire must carry the stable id: {wire_ids}"
    assert states_at_publish == ["queued"], (
        f"the command must be recorded queued before it is published, saw {states_at_publish}"
    )
    row = pool.table.find(TENANT, _DISPATCH_IDEMPOTENCY_KEY)
    assert row is not None, "the dispatched command left no device_commands_log row"
    assert (row["delivery_state"], row["triggered_by"]) == ("published", "decision_dispatch"), (
        f"after publish the row must be published by the dispatch path: {row}"
    )

    ack = json.dumps(_ack_v2(command_id=_DISPATCH_IDEMPOTENCY_KEY)).encode()
    decision = asyncio.run(act.handle_device_ack(_ack_topic(), ack))

    assert (decision.accepted, decision.target) == (True, "device_acked"), (
        f"a signed device ack of a dispatched command was refused: {decision.reason}"
    )
    assert row["delivery_state"] == "device_acked" and row["device_acked_at"], (
        f"the ack decision was not persisted: {row}"
    )


@pytest.mark.parametrize("raises", [False, True])
def test_queue_gate_dispatch(wired, monkeypatch, raises):
    act, _, pool = wired

    async def unavailable(**kwargs):
        if raises:
            raise TimeoutError("commit outcome unknown")
        return False

    monkeypatch.setattr(act, "record_command_queued", unavailable)
    receipts, wire_ids = _run_dispatch(act, monkeypatch)
    assert wire_ids == []
    assert [r["receipt_status"] for r in receipts] == ["failed"]
    assert receipts[0]["receipt_payload"]["reason"] == "command_queue_unavailable"
    assert pool.table.rows == []


@pytest.mark.parametrize("command", ["start", "close", "off"])
def test_queue_gate_manual(wired, monkeypatch, command):
    from fastapi import HTTPException

    act, router, pool = wired

    async def unavailable(**kwargs):
        return False

    monkeypatch.setattr(act, "record_command_queued", unavailable)
    if command == "start":
        with pytest.raises(HTTPException) as error:
            _send(act, router, command=command)
        assert error.value.status_code == 503
        assert _FakeMQTT.published == []
    else:
        result = _send(act, router, command=command)
        assert result["sent"] and result["queue_recorded"] is False
        [(_, wire)] = _FakeMQTT.published
        assert (wire["v"], wire["cmd"], wire["id"]) == (2, "CLOSE", result["command_id"])
        assert result["delivery_state"] == "untracked"
    assert pool.table.rows == []


def test_a_failed_dispatch_publish_is_recorded_publish_failed(wired, monkeypatch):
    act, _router_mod, pool = wired

    class _Down(_FakeMQTT):
        async def __aenter__(self):
            raise OSError("broker down")

    monkeypatch.setattr(act, "MQTTClient", _Down)
    receipts, _wire_ids = _run_dispatch(act, monkeypatch)
    assert [r["receipt_status"] for r in receipts] == ["failed"], f"receipts: {receipts}"
    row = pool.table.find(TENANT, _DISPATCH_IDEMPOTENCY_KEY)
    assert row is not None and row["delivery_state"] == "publish_failed", (
        f"a failed dispatch publish must be recorded publish_failed: {row}"
    )


@pytest.mark.parametrize(
    ("status", "reply", "expected"),
    [
        (200, {"allowed": True, "reason": None}, None),
        (
            200,
            {"allowed": False, "reason": "water_salinity_gate_blocked"},
            "water_salinity_gate_blocked",
        ),
        (
            200,
            {"allowed": False, "reason": "soil_salinity_review_required"},
            "soil_salinity_review_required",
        ),
        (
            200,
            {"allowed": True, "reason": None, "field_id": "other-field"},
            "water_preopen_unavailable",
        ),
        (
            200,
            {"allowed": True, "reason": None, "duration_ms": 120_000},
            "water_preopen_unavailable",
        ),
        (
            200,
            {"allowed": True, "reason": None, "tenant_id": "tenant-other"},
            "water_preopen_unavailable",
        ),
        (200, {"allowed": True, "reason": None, "device_id": "other"}, "water_preopen_unavailable"),
        (
            200,
            {"allowed": True, "reason": None, "execution_request_id": "other"},
            "water_preopen_unavailable",
        ),
        (
            200,
            {"allowed": True, "reason": None, "duration_ms": 60000.0},
            "water_preopen_unavailable",
        ),
        (
            200,
            {"allowed": True, "reason": None, "dispatch_authorization_id": "other"},
            "water_preopen_unavailable",
        ),
        (503, {"allowed": True, "reason": None}, "water_preopen_unavailable"),
        (
            200,
            {"allowed": True, "reason": "water_salinity_gate_blocked"},
            "water_preopen_unavailable",
        ),
        (200, {"allowed": False, "reason": "owner_unknown"}, "water_preopen_unavailable"),
        (200, {"allowed": 1, "reason": None}, "water_preopen_unavailable"),
        (200, [], "water_preopen_unavailable"),
        (200, None, "water_preopen_unavailable"),
        (307, {}, "water_preopen_unavailable"),
        (None, None, "water_preopen_unavailable"),
    ],
    ids=[
        "allow",
        "owner-refusal",
        "soil-refusal",
        "wrong-field",
        "wrong-duration",
        "wrong-tenant",
        "wrong-device",
        "wrong-request",
        "float-duration",
        "wrong-authorization",
        "error-status-with-allow-body",
        "contradictory-allow-with-refusal",
        "unknown-reason",
        "nonboolean-allow",
        "nonobject",
        "invalid-json",
        "redirect",
        "timeout",
    ],
)
@pytest.mark.asyncio
async def test_water_preopen_accepts_only_a_matching_owner_verdict(
    act, monkeypatch, status, reply, expected
):
    from shared.security.service_tenant_assertion import verify_tenant_assertion

    key = secrets.token_urlsafe(32)
    monkeypatch.setenv("ACTUATOR_WATER_ASSERTION_KEY", key)
    monkeypatch.setenv("ACTUATOR_WATER_ASSERTION_KEY_ID", "test-key")
    monkeypatch.setenv("ACTUATOR_WATER_PLATFORM_URL", "http://water-owner.test")
    binding = {
        "tenant_id": TENANT,
        "field_id": "field-9",
        "device_id": "valve-a",
        "duration_ms": 60_000,
        "execution_request_id": "exec-req-1",
        "dispatch_authorization_id": "owner-authorized",
    }
    requests = []

    def owner(request: httpx.Request) -> httpx.Response:
        requests.append(request)
        assert request.url.host == "water-owner.test"
        assert request.url.path == "/internal/fields/field-9/state"
        assert dict(request.url.params) == {
            "tenant_id": TENANT,
            "water_preopen": "1",
            "device_id": "valve-a",
            "duration_ms": "60000",
            "execution_request_id": "exec-req-1",
            "dispatch_authorization_id": "owner-authorized",
        }
        assert request.method == "GET"
        assert request.headers["X-Service-Name"] == "actuator-service"
        verify_tenant_assertion(
            request.headers["X-Tenant-Assertion"],
            {"test-key": key},
            "actuator-service",
            TENANT,
            expected_method="GET",
            expected_path=request.url.raw_path.decode("ascii"),
            expected_request_id=request.headers["X-Request-Id"],
        )
        if status is None:
            raise httpx.ReadTimeout("test timeout", request=request)
        if status == 307:
            return httpx.Response(307, headers={"Location": "http://other-owner.test/water"})
        if reply is None:
            return httpx.Response(status, content=b"invalid JSON")
        return httpx.Response(
            status, json={**binding, **reply} if isinstance(reply, dict) else reply
        )

    async with httpx.AsyncClient(transport=httpx.MockTransport(owner)) as client:
        assert await act._water_preopen_blocker(client, **binding) == expected
    assert len(requests) == 1


@pytest.mark.parametrize(
    ("reply", "expected"),
    [
        ({"allowed": True, "reason": None}, None),
        (
            {"allowed": False, "reason": "automatic_run_evidence_changed"},
            "automatic_run_evidence_changed",
        ),
        ({"allowed": False, "reason": "automatic_run_not_in_force"}, "automatic_run_not_in_force"),
        (
            {"allowed": False, "reason": "water_ledger_decision_not_current"},
            "water_ledger_decision_not_current",
        ),
        # An answer about another opening, or one that does not say which, opens nothing.
        ({"allowed": True, "reason": None, "run_opening": 2}, "water_preopen_unavailable"),
        ({"allowed": True, "reason": None, "run_opening": None}, "water_preopen_unavailable"),
        ({"allowed": True, "reason": None, "execution_plan_id": "p"}, "water_preopen_unavailable"),
        ({"allowed": True, "reason": None, "execution_plan_id": None}, "water_preopen_unavailable"),
    ],
)
@pytest.mark.asyncio
async def test_the_opening_of_a_run_is_named_to_the_platform(act, monkeypatch, reply, expected):
    monkeypatch.setenv("ACTUATOR_WATER_ASSERTION_KEY", secrets.token_urlsafe(32))
    monkeypatch.setenv("ACTUATOR_WATER_PLATFORM_URL", "http://water-owner.test")
    binding = {
        "tenant_id": TENANT,
        "field_id": "field-9",
        "device_id": "valve-a",
        "duration_ms": 60_000,
        "execution_request_id": "exec-req-1",
        "dispatch_authorization_id": "owner-authorized",
        "execution_plan_id": "plan-1",
        "run_opening": 3,
    }
    asked = []

    def owner(request: httpx.Request) -> httpx.Response:
        asked.append(dict(request.url.params))
        return httpx.Response(200, json={**binding, **reply})

    async with httpx.AsyncClient(transport=httpx.MockTransport(owner)) as client:
        assert await act._water_preopen_blocker(client, **binding) == expected
    assert [(q["execution_plan_id"], q["run_opening"]) for q in asked] == [("plan-1", "3")]


@pytest.mark.parametrize("configured_key", [None, "short"])
@pytest.mark.asyncio
async def test_water_preopen_without_a_valid_key_does_not_contact_platform(
    act, monkeypatch, configured_key
):
    if configured_key is None:
        monkeypatch.delenv("ACTUATOR_WATER_ASSERTION_KEY", raising=False)
    else:
        monkeypatch.setenv("ACTUATOR_WATER_ASSERTION_KEY", configured_key)

    def unexpected_request(_request):
        pytest.fail("a request without a scoped key reached the water owner")

    async with httpx.AsyncClient(transport=httpx.MockTransport(unexpected_request)) as client:
        reason = await act._water_preopen_blocker(
            client,
            tenant_id=TENANT,
            field_id="field-9",
            device_id="valve-a",
            duration_ms=60_000,
            execution_request_id="exec-req-1",
        )
    assert reason == "water_preopen_unavailable"


def test_health_reports_usable_water_key_configuration(act, monkeypatch):
    from fastapi.testclient import TestClient

    client = TestClient(act.app)
    for key, configured in (("", False), ("short", False), (secrets.token_urlsafe(32), True)):
        monkeypatch.setenv("ACTUATOR_WATER_ASSERTION_KEY", key)
        response = client.get("/healthz")
        assert response.status_code == 200
        assert response.json()["status"] == "alive"
        assert response.json()["water_preopen_key_configured"] is configured
        if key and configured:
            assert key not in response.text


@pytest.mark.parametrize(
    "reason",
    [
        "water_salinity_gate_blocked",
        "soil_salinity_review_required",
        "automatic_well_reservation_required",
        "automatic_well_reservation_settled",
        "automatic_well_reservation_not_live",
        "automatic_well_reservation_not_for_this_opening",
        "automatic_well_reservation_source_changed",
        "automatic_well_reservation_outside_window",
    ],
)
def test_fresh_water_refusal_holds_open_after_mqtt_connect(wired, monkeypatch, reason):
    act, _, _ = wired
    sequence = []

    class Broker(_FakeMQTT):
        async def __aenter__(self):
            sequence.append("connected")
            return self

        async def publish(self, *_a, **_kw):
            pytest.fail("a water-blocked OPEN reached the broker")

    async def refuse_water(_client, **binding):
        sequence.append("water_check")
        assert binding == {
            "tenant_id": TENANT,
            "field_id": "field-9",
            "device_id": "valve-a",
            "duration_ms": 60_000,
            "execution_request_id": "exec-req-1",
        }
        assert reason in act._WATER_REFUSAL_REASONS
        return reason if "connected" in sequence else None

    monkeypatch.setattr(act, "MQTTClient", Broker)
    receipts, wire_ids = _run_dispatch(act, monkeypatch, water_preopen=refuse_water)
    assert sequence == ["water_check", "connected", "water_check"]
    assert wire_ids == []
    assert receipts[0]["receipt_status"] == "failed"
    payload = receipts[0]["receipt_payload"]
    assert payload["device_validation"] == reason
    assert payload["published"] is False
    assert payload["nothing_sent"] is True


@pytest.mark.parametrize("at_broker", [False, True])
def test_temporary_water_outage_prioritizes_late_close_and_retries_same_open(
    wired, monkeypatch, at_broker
):
    act, _, pool = wired
    watched = []
    item = _dispatch_item()
    second = _dispatch_item(request_id="another-open", device="valve-b")
    late = _dispatch_item("close", request_id="late-close", device="valve-c")

    async def water(_client, **binding):
        watched.append(binding["execution_request_id"])
        if at_broker and len(watched) == 1:
            return None
        return "water_preopen_unavailable"

    receipts, wire_ids = _run_dispatch(
        act,
        monkeypatch,
        item=item,
        extra_items=(second,),
        late_closes=(late,),
        water_preopen=water,
    )
    assert watched == [item["execution_request_id"]] * (2 if at_broker else 1)
    assert wire_ids == ["late-close"]
    assert [r["receipt_payload"]["command"] for r in receipts] == ["close"]
    assert pool.table.find(TENANT, _DISPATCH_IDEMPOTENCY_KEY) is None

    receipts, wire_ids = _run_dispatch(act, monkeypatch, item=item, recovery=True)
    assert wire_ids == ["late-close", _DISPATCH_IDEMPOTENCY_KEY]
    assert [r["receipt_status"] for r in receipts] == ["accepted"]
    assert pool.table.find(TENANT, _DISPATCH_IDEMPOTENCY_KEY)["delivery_state"] == "published"


def test_slow_successful_water_check_does_not_batch_late_close_behind_other_opens(
    wired, monkeypatch
):
    act, _, _ = wired
    noted = []
    monkeypatch.setattr(act, "_DISPATCH_CLOSE_RECHECK_SEC", 0.02)

    async def water(_client, **binding):
        noted.append(binding["execution_request_id"])
        if len(noted) == 1:
            await asyncio.sleep(0.04)
        return None

    second = _dispatch_item(request_id="another-open", device="valve-b")
    late = _dispatch_item("close", request_id="late-close", device="valve-c")
    receipts, wire_ids = _run_dispatch(
        act,
        monkeypatch,
        extra_items=(second,),
        late_closes=(late,),
        water_preopen=water,
        expected=3,
    )
    assert wire_ids == [_DISPATCH_IDEMPOTENCY_KEY, "late-close", "another-open:idem"]
    assert [r["receipt_payload"]["command"] for r in receipts] == [
        "open_valve",
        "close",
        "open_valve",
    ]


def test_mqtt_deadline_during_final_water_check_keeps_request_recoverable(wired, monkeypatch):
    act, _, pool = wired
    monkeypatch.setattr(act, "OPEN_PUBLISH_WINDOW_SEC", 0.03)
    calls = 0
    final_cancelled = False

    async def water(_client, **_binding):
        nonlocal calls, final_cancelled
        calls += 1
        if calls == 1:
            return None
        try:
            await asyncio.Event().wait()
        finally:
            final_cancelled = True

    assert _run_dispatch(act, monkeypatch, water_preopen=water, expected=0) == ([], [])
    assert calls == 2 and final_cancelled
    assert pool.table.find(TENANT, _DISPATCH_IDEMPOTENCY_KEY) is None


def test_unreadable_existing_dispatch_evidence_does_not_burn_claim(wired, monkeypatch):
    act, _, pool = wired
    original = act._existing_command_reason

    async def offline(*_args, **_kwargs):
        raise TimeoutError("commands table temporarily unavailable")

    async def unexpected_water(*_args, **_kwargs):
        pytest.fail("a request with unreadable delivery evidence started a water check")

    monkeypatch.setattr(act, "_existing_command_reason", offline)
    assert _run_dispatch(act, monkeypatch, water_preopen=unexpected_water, expected=0) == ([], [])
    assert pool.table.find(TENANT, _DISPATCH_IDEMPOTENCY_KEY) is None

    monkeypatch.setattr(act, "_existing_command_reason", original)
    receipts, wire_ids = _run_dispatch(act, monkeypatch, recovery=True)
    assert wire_ids == [_DISPATCH_IDEMPOTENCY_KEY]
    assert receipts[0]["receipt_status"] == "accepted"


def test_broker_replays_the_claim_to_prioritize_a_same_device_close_known_only_to_decision(
    wired, monkeypatch
):
    act, _, pool = wired
    claims = []
    checked = []
    late = _dispatch_item("close", request_id="late-close")
    late["requested_at"] = "2026-11-16T08:00:01+00:00"

    async def water(_client, **_binding):
        checked.append(True)
        assert await act._closed_since(None, TENANT, "valve-a", 0) is None
        assert pool.table.rows == []
        return None

    receipts, wire_ids = _run_dispatch(
        act,
        monkeypatch,
        water_preopen=water,
        claims=claims,
        late_closes=(late,),
        expected=2,
        claim_outcomes=(
            (200, _claim_snapshot()),
            (200, _claim_snapshot(replay=True, later_close_requested_at=late["requested_at"])),
        ),
    )
    assert checked == [True, True]
    assert wire_ids == ["late-close"]
    assert claims[0] == claims[1]
    assert [r["receipt_status"] for r in receipts] == ["failed", "accepted"]
    assert receipts[0]["receipt_payload"]["reason"] == "superseded_by_close"
    assert receipts[0]["receipt_payload"]["nothing_sent"] is True
    assert pool.table.find(TENANT, _DISPATCH_IDEMPOTENCY_KEY) is None


def test_a_recovered_request_whose_claim_is_said_to_be_new_opens_nothing(wired, monkeypatch):
    """It was claimed before, so nobody can say when, nor how much of its time is left."""
    act, _, _ = wired
    receipts, wire_ids = _run_dispatch(
        act,
        monkeypatch,
        recovery=True,
        expected=0,
        claim_outcomes=((200, _claim_snapshot(replay=False)),),
    )
    assert (receipts, wire_ids) == ([], [])


def test_a_close_asked_for_in_the_same_microsecond_stops_the_opening(wired, monkeypatch):
    act, _, _ = wired
    item = _dispatch_item()
    again = _claim_snapshot(replay=True, later_close_requested_at=item["requested_at"])
    receipts, wire_ids = _run_dispatch(
        act, monkeypatch, item=item, claim_outcomes=((200, _claim_snapshot()), (200, again))
    )
    assert wire_ids == []
    assert receipts[0]["receipt_payload"]["device_validation"] == "superseded_by_close"


def test_failed_broker_claim_recheck_preserves_the_original_request_for_recovery(
    wired, monkeypatch
):
    act, _, pool = wired
    assert _run_dispatch(
        act,
        monkeypatch,
        expected=0,
        claim_outcomes=((200, _claim_snapshot()), (503, {})),
    ) == ([], [])
    assert pool.table.find(TENANT, _DISPATCH_IDEMPOTENCY_KEY) is None
    receipts, wire_ids = _run_dispatch(act, monkeypatch, recovery=True)
    assert wire_ids == [_DISPATCH_IDEMPOTENCY_KEY]
    assert receipts[0]["receipt_status"] == "accepted"


def test_broker_claim_recheck_withholds_open_when_its_plan_window_has_shortened(wired, monkeypatch):
    act, _, _ = wired
    receipts, wire_ids = _run_dispatch(
        act,
        monkeypatch,
        claim_outcomes=(
            (200, _claim_snapshot(plan_window_remaining_s=120)),
            (200, _claim_snapshot(replay=True, plan_window_remaining_s=59)),
        ),
    )
    assert wire_ids == []
    assert receipts[0]["receipt_status"] == "failed"
    assert receipts[0]["receipt_payload"]["device_validation"] == "duration_exceeds_plan_window"


@pytest.mark.parametrize(
    "second_claim",
    [
        {},
        _claim_snapshot(replay=True, persisted=False),
        _claim_snapshot("different", replay=True),
        _claim_snapshot(replay=True, claim_age_s=None),
        _claim_snapshot(replay=False),
        *(
            {k: v for k, v in _claim_snapshot(replay=True).items() if k != missing}
            for missing in ("replay", "later_close_requested_at", "plan_window_remaining_s")
        ),
    ],
)
def test_malformed_successful_claim_replay_does_not_authorize_open(
    wired, monkeypatch, second_claim
):
    act, _, pool = wired
    receipts, ids = _run_dispatch(
        act,
        monkeypatch,
        expected=0,
        claim_outcomes=((200, _claim_snapshot()), (200, second_claim)),
    )
    assert (receipts, ids) == ([], [])
    assert pool.table.find(TENANT, _DISPATCH_IDEMPOTENCY_KEY) is None


def test_expired_recovered_claim_is_not_granted_a_fresh_window(wired, monkeypatch):
    act, _, pool = wired

    async def unexpected_water(*_a, **_kw):
        pytest.fail("an expired claim reached the water owner")

    receipts, ids = _run_dispatch(
        act,
        monkeypatch,
        recovery=True,
        claim_body={"claim_age_s": 45.0},
        water_preopen=unexpected_water,
    )
    assert ids == [] and pool.table.rows == []
    assert receipts[0]["receipt_status"] == "failed"
    assert receipts[0]["receipt_payload"]["reason"] == "claim_too_old"
    assert receipts[0]["receipt_payload"]["nothing_sent"] is True


@pytest.mark.parametrize("age", [None, -1.0, True, float("inf"), "20"])
def test_recovery_requires_typed_original_claim_age(wired, monkeypatch, age):
    act, _, pool = wired
    claims = []
    receipts, ids = _run_dispatch(
        act,
        monkeypatch,
        recovery=True,
        claim_body={"claim_age_s": age},
        claims=claims,
        expected=0,
    )
    assert (receipts, ids, pool.table.rows) == ([], [], [])
    assert len(claims) == 1


def test_older_claim_without_age_recovers_publication_but_cannot_resume_an_unsent_open(
    wired, monkeypatch
):
    act, _, pool = wired
    recovering = _claim_snapshot(replay=True)
    del recovering["claim_age_s"]
    args = {"recovery": True, "claim_outcomes": ((200, recovering),)}
    assert _run_dispatch(act, monkeypatch, expected=0, **args) == ([], [])
    assert pool.table.rows == []

    _run_dispatch(act, monkeypatch)
    receipts, ids = _run_dispatch(act, monkeypatch, **args)
    assert receipts[0]["receipt_status"] == "accepted"
    assert ids == [_DISPATCH_IDEMPOTENCY_KEY]
    assert pool.table.rows[0]["delivery_state"] == "published"


def test_broker_replay_can_shorten_the_original_claim_window(wired, monkeypatch):
    act, _, pool = wired
    receipts, ids = _run_dispatch(
        act,
        monkeypatch,
        claim_outcomes=(
            (200, _claim_snapshot()),
            (200, _claim_snapshot(replay=True, claim_age_s=45.0)),
        ),
    )
    assert ids == [] and pool.table.rows == []
    assert receipts[0]["receipt_payload"]["reason"] == "claim_too_old"
    assert receipts[0]["receipt_payload"]["nothing_sent"] is True


def test_faster_replay_does_not_extend_original_deadline_after_the_queue_write(wired, monkeypatch):
    act, _, pool = wired
    prepare = act._prepare_publication
    feeds = act._dispatch_feeds
    elapsed = 0.0
    clock_installed = False
    monkeypatch.setattr(act, "OPEN_PUBLISH_WINDOW_SEC", 60.0)

    async def feeds_with_clock(*args):
        nonlocal clock_installed
        if not clock_installed:
            loop = asyncio.get_running_loop()
            real_clock = loop.time
            monkeypatch.setattr(loop, "time", lambda: real_clock() + elapsed)
            clock_installed = True
        return await feeds(*args)

    class Broker(_FakeMQTT):
        async def __aenter__(self):
            nonlocal elapsed
            elapsed += 20
            return self

    async def stall_after_insert(**kwargs):
        nonlocal elapsed
        queued = await prepare(**kwargs)
        if kwargs.get("existing_only") is not True:
            # Pause past the original claim but within a fresh 45-second replay window.
            elapsed += 26
        return queued

    monkeypatch.setattr(act, "_dispatch_feeds", feeds_with_clock)
    monkeypatch.setattr(act, "MQTTClient", Broker)
    monkeypatch.setattr(act, "_prepare_publication", stall_after_insert)
    receipts, ids = _run_dispatch(act, monkeypatch)
    assert ids == []
    assert receipts[0]["receipt_status"] == "failed"
    assert "nothing_sent" not in receipts[0]["receipt_payload"]
    assert [row["delivery_state"] for row in pool.table.rows] == ["publish_failed"]


def test_claim_deadline_during_final_water_check_proves_no_handoff(wired, monkeypatch):
    act, _, pool = wired
    monkeypatch.setattr(act, "OPEN_CLAIM_MAX_AGE_SEC", 0.15)
    calls = 0
    final_cancelled = False

    async def water(_client, **_binding):
        nonlocal calls, final_cancelled
        calls += 1
        if calls == 1:
            return None
        try:
            await asyncio.Event().wait()
        finally:
            final_cancelled = True

    receipts, ids = _run_dispatch(act, monkeypatch, water_preopen=water)
    assert calls == 2 and final_cancelled
    assert ids == [] and pool.table.rows == []
    assert receipts[0]["receipt_payload"]["reason"] == "claim_too_old"
    assert receipts[0]["receipt_payload"]["nothing_sent"] is True


def test_unknown_broker_outcome_never_claims_nothing_sent(wired, monkeypatch):
    act, _, pool = wired

    class Broker(_FakeMQTT):
        async def publish(self, *args, **kwargs):
            await super().publish(*args, **kwargs)
            raise TimeoutError("broker acknowledgement lost")

    monkeypatch.setattr(act, "MQTTClient", Broker)
    receipts, ids = _run_dispatch(act, monkeypatch)
    assert ids == [_DISPATCH_IDEMPOTENCY_KEY]
    assert [row["delivery_state"] for row in pool.table.rows] == ["queued"]
    assert receipts[0]["receipt_status"] == "failed"
    payload = receipts[0]["receipt_payload"]
    assert payload["reason"] == cd.OUTCOME_UNKNOWN and "nothing_sent" not in payload


def test_recovery_keeps_uncertain_handoff_pending_when_device_is_offline(wired, monkeypatch):
    act, _, pool = wired

    class Broker(_FakeMQTT):
        async def publish(self, *args, **kwargs):
            await super().publish(*args, **kwargs)
            raise TimeoutError("broker acknowledgement lost")

    monkeypatch.setattr(act, "MQTTClient", Broker)
    _run_dispatch(act, monkeypatch)

    async def offline(*_args, **_kwargs):
        return False, "device_not_online", None

    receipts, ids = _run_dispatch(
        act, monkeypatch, recovery=True, expected=0, device_validation=offline
    )
    assert receipts == []
    assert ids == [_DISPATCH_IDEMPOTENCY_KEY]
    assert [row["delivery_state"] for row in pool.table.rows] == ["queued"]


@pytest.mark.parametrize("during", ["close", "kill-switch"])
def test_open_rechecks_latest_close_and_kill_switch_after_the_water_verdict(
    wired, monkeypatch, during
):
    act, _, _ = wired
    calls = 0

    async def water(_client, **binding):
        nonlocal calls
        calls += 1
        if calls < 2:
            return None
        if during == "close":
            act._note_close(TENANT, binding["device_id"], None)
        else:

            async def halted(*_args, **_kwargs):
                return True, "held-at-broker"

            monkeypatch.setattr(act, "is_actuation_halted", halted)
        return None

    receipts, wire_ids = _run_dispatch(act, monkeypatch, water_preopen=water)
    assert calls == 2
    assert wire_ids == []
    assert receipts[0]["receipt_status"] == "failed"
    payload = receipts[0]["receipt_payload"]
    if during == "close":
        assert payload["reason"] == "superseded_by_close"
    else:
        assert payload["device_validation"] == "killswitch:held-at-broker"


@pytest.mark.parametrize("failed_check", ["close", "switch"])
def test_failure_of_final_safety_read_refuses_open_without_claiming_no_send(
    wired, monkeypatch, failed_check
):
    act, _, pool = wired
    failure_reached = False
    original_switch = act._consult_killswitch

    async def failed_close(*_args):
        nonlocal failure_reached
        failure_reached = True
        raise ConnectionError("CLOSE evidence unavailable")

    async def failed_switch(*args, **kwargs):
        nonlocal failure_reached
        if pool.table.find(TENANT, _DISPATCH_IDEMPOTENCY_KEY):
            assert args == (TENANT, "field-9", "valve-a")
            failure_reached = True
            raise ConnectionError("switch evidence unavailable")
        return await original_switch(*args, **kwargs)

    if failed_check == "close":
        monkeypatch.setattr(act, "_overtaking_close", failed_close)
    else:
        monkeypatch.setattr(act, "_consult_killswitch", failed_switch)
    receipts, ids = _run_dispatch(act, monkeypatch)
    assert failure_reached and ids == []
    assert [row["delivery_state"] for row in pool.table.rows] == ["publish_failed"]
    assert receipts[0]["receipt_status"] == "failed"
    payload = receipts[0]["receipt_payload"]
    assert payload["device_validation"] == "prepublication_safety_unavailable"
    assert "nothing_sent" not in payload


def test_local_close_arriving_during_final_switch_read_blocks_transport(wired, monkeypatch):
    act, _, pool = wired
    scoped_reads = 0

    async def switch(_conn, tenant_id, *, field_id, valve_id, command):
        nonlocal scoped_reads
        if field_id == "field-9":
            scoped_reads += 1
            if scoped_reads == 2:
                assert (
                    pool.table.find(TENANT, _DISPATCH_IDEMPOTENCY_KEY)["delivery_state"] == "queued"
                )
                act._note_close(tenant_id, valve_id, None)
        return False, None

    receipts, ids = _run_dispatch(act, monkeypatch, kill_switch=switch)
    assert scoped_reads == 2 and ids == []
    assert [row["delivery_state"] for row in pool.table.rows] == ["publish_failed"]
    assert receipts[0]["receipt_status"] == "failed"
    payload = receipts[0]["receipt_payload"]
    assert payload["device_validation"] == "superseded_by_close"
    assert payload["nothing_sent"] is True


@pytest.mark.parametrize("claimed", [None, "decision-auth", "inconsistent"])
def test_dispatch_water_binding_comes_from_decision_never_command_payload(
    wired, monkeypatch, claimed
):
    act, _, _ = wired
    item = _dispatch_item()
    item["dispatch_authorization_id"] = "decision-auth"
    item["command_payload"]["payload"]["dispatch_authorization_id"] = "untrusted"
    authorizations = []

    async def water(_client, **binding):
        authorizations.append(binding.get("dispatch_authorization_id"))
        return None

    _run_dispatch(
        act,
        monkeypatch,
        item=item,
        water_preopen=water,
        claim_body={"dispatch_authorization_id": claimed} if claimed is not None else {},
        expected=int(claimed != "inconsistent"),
    )
    assert authorizations == ([] if claimed == "inconsistent" else ["decision-auth"] * 2)


@pytest.mark.asyncio
async def test_water_owner_deadline_bounds_the_get_without_network(act, monkeypatch):
    assert act._WATER_OWNER_TIMEOUT_SEC == 2.0
    monkeypatch.setattr(act, "_WATER_OWNER_TIMEOUT_SEC", 0.02)
    monkeypatch.setenv("ACTUATOR_WATER_ASSERTION_KEY", secrets.token_urlsafe(32))
    cancelled = asyncio.Event()

    async def stalled(_request):
        try:
            await asyncio.Event().wait()
        finally:
            cancelled.set()

    async with httpx.AsyncClient(transport=httpx.MockTransport(stalled)) as client:
        verdict = await asyncio.wait_for(
            act._water_preopen_blocker(
                client,
                tenant_id=TENANT,
                field_id="field-9",
                device_id="valve-a",
                duration_ms=60_000,
                execution_request_id="request",
            ),
            timeout=0.5,
        )
    assert cancelled.is_set()
    assert verdict == "water_preopen_unavailable"


@pytest.mark.asyncio
async def test_mqtt_does_not_hand_over_open_after_callback_passes_its_deadline(wired):
    from time import sleep

    act, _, _ = wired
    reached_gate = False

    async def before_publish():
        nonlocal reached_gate
        reached_gate = True
        # No await here lets the test exercise the explicit check after the callback.
        sleep(0.11)
        return True

    sent = await act.send_mqtt_command(
        "valve-a",
        "open_valve",
        {"duration_sec": 60},
        tenant_id=TENANT,
        field_id="field-9",
        publish_by=asyncio.get_running_loop().time() + 0.1,
        before_publish=before_publish,
    )
    assert reached_gate and sent is False
    assert _FakeMQTT.published == []


def test_governed_close_does_not_consult_water_gate(wired, monkeypatch):
    act, _, _ = wired

    async def unexpected_water_check(*_a, **_kw):
        pytest.fail("a CLOSE waits on the water owner")

    receipts, wire_ids = _run_dispatch(
        act, monkeypatch, command="close", water_preopen=unexpected_water_check
    )
    assert len(wire_ids) == 1
    assert _FakeMQTT.published[0][1]["cmd"] == "CLOSE"
    assert receipts[0]["receipt_status"] == "accepted"


def test_recovery_of_acked_dispatch_reuses_evidence_without_publishing(wired, monkeypatch):
    act, _router_mod, pool = wired
    _run_dispatch(act, monkeypatch)
    ack = json.dumps(_ack_v2(command_id=_DISPATCH_IDEMPOTENCY_KEY)).encode()
    assert asyncio.run(act.handle_device_ack(_ack_topic(), ack)).accepted, "first ack refused"

    async def unexpected_water(*_args, **_kwargs):
        pytest.fail("reusing a verified prior outcome does not start a new water check")

    receipts, wire_ids = _run_dispatch(
        act, monkeypatch, water_preopen=unexpected_water, recovery=True
    )
    assert wire_ids == [_DISPATCH_IDEMPOTENCY_KEY]
    assert receipts[0]["receipt_payload"]["reason"] == "existing_device_acked"

    rows = [r for r in pool.table.rows if r["command_id"] == _DISPATCH_IDEMPOTENCY_KEY]
    assert len(rows) == 1, f"a republish must not duplicate the command row: {rows}"
    assert rows[0]["delivery_state"] == "device_acked", f"acked state regressed: {rows[0]}"


@pytest.mark.parametrize("current_refusal", ["device_offline", "scoped_halt", "tenant_halt"])
def test_recovery_preserves_published_open_after_preflight_changes(
    wired, monkeypatch, current_refusal
):
    act, _, pool = wired
    item = {**_dispatch_item(), "execution_plan_id": "owner-plan"}
    _run_dispatch(act, monkeypatch, item=item)

    async def current_device(_tenant, _device, field_id, _command=None):
        if current_refusal == "device_offline":
            return False, "device_not_online", None
        return True, "ok", field_id

    async def current_switch(*_args, field_id=None, **_kwargs):
        halted = current_refusal == "tenant_halt" or (
            current_refusal == "scoped_halt" and field_id == "field-9"
        )
        return (True, "emergency-halt") if halted else (False, None)

    receipts, ids = _run_dispatch(
        act,
        monkeypatch,
        item=item,
        recovery=True,
        claim_body={"claim_age_s": float("nan")},
        device_validation=current_device,
        kill_switch=current_switch,
    )
    assert ids == [_DISPATCH_IDEMPOTENCY_KEY]
    assert [row["delivery_state"] for row in pool.table.rows] == ["published"]
    assert receipts[0]["receipt_status"] == "accepted"
    payload = receipts[0]["receipt_payload"]
    assert payload["reason"] == "existing_published" and payload["published"] is True
    assert "nothing_sent" not in payload


def test_recovered_open_without_prior_handoff_stays_held_under_tenant_halt(wired, monkeypatch):
    act, _, pool = wired

    async def halted(*_args, **_kwargs):
        return True, "emergency-halt"

    receipts, ids = _run_dispatch(act, monkeypatch, recovery=True, expected=0, kill_switch=halted)
    assert receipts == [] and ids == [] and pool.table.rows == []


# ─── A malformed broker URL stops a listener with one logged error (#1558 follow-up) ───
# The AST test in tests_v9/test_xiaozhi_review_followups.py proves the parse sits inside a
# try; this proves the behaviour: the listener returns, logs exactly one error without
# leaking the URL's secret, and never constructs an MQTT client.
@pytest.mark.parametrize(
    "listener, gate",
    [
        ("mqtt_ack_listener", "_any_command_path_enabled"),
        ("mqtt_sensor_listener", "_automation_actuation_enabled"),
    ],
)
def test_a_malformed_broker_url_stops_the_listener_with_one_error(
    act, monkeypatch, caplog, listener, gate
):
    constructed = []

    class _NeverConnect:
        def __init__(self, *args, **kwargs):
            constructed.append((args, kwargs))
            raise AssertionError("an MQTT client was constructed for a malformed URL")

    monkeypatch.setattr(act, "ACTUATOR_MODE", "real")
    monkeypatch.setattr(act, "MQTT_BROKER_URL", "mqtt://operator:s3cret-pw@broker:1883")
    monkeypatch.setattr(act, "MQTTClient", _NeverConnect)
    monkeypatch.setattr(act, gate, lambda *_args, **_kwargs: True)
    caplog.set_level("ERROR", logger="actuator-service")

    asyncio.run(asyncio.wait_for(getattr(act, listener)(), timeout=2))

    errors = [r for r in caplog.records if r.levelname == "ERROR"]
    assert len(errors) == 1, [r.getMessage() for r in errors]
    assert "MQTT_BROKER_URL" in errors[0].getMessage()
    assert "s3cret-pw" not in errors[0].getMessage()
    assert constructed == []


@pytest.mark.parametrize(
    ("asked", "answered"), [(None, "auth-1"), ("auth-1", None), (None, None), ("auth-1", "auth-1")]
)
@pytest.mark.asyncio
async def test_an_answer_about_another_authorization_opens_nothing(
    act, monkeypatch, asked, answered
):
    """Also when only one side names one: the well's hold belongs to that authorization."""
    monkeypatch.setenv("ACTUATOR_WATER_ASSERTION_KEY", secrets.token_urlsafe(32))
    monkeypatch.setenv("ACTUATOR_WATER_ASSERTION_KEY_ID", "test-key")
    monkeypatch.setenv("ACTUATOR_WATER_PLATFORM_URL", "http://water-owner.test")
    ask = {
        "tenant_id": TENANT,
        "field_id": "field-9",
        "device_id": "valve-a",
        "duration_ms": 60_000,
        "execution_request_id": "exec-req-1",
    }
    reply = {**ask, "allowed": True, "reason": None}
    if answered:
        reply["dispatch_authorization_id"] = answered
    transport = httpx.MockTransport(lambda _request: httpx.Response(200, json=reply))
    async with httpx.AsyncClient(transport=transport) as client:
        said = await act._water_preopen_blocker(client, **ask, dispatch_authorization_id=asked)
    assert said == (None if asked == answered else "water_preopen_unavailable")
