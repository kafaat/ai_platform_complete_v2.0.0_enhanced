#!/usr/bin/env python3
"""انحدارات حزمة سلامة المشغّلات A1–A5/A7 (تدقيق 2026-11-01، ② السلامة الفيزيائيّة).

كلّ اختبار يُشغّل الدالّة الحقيقيّة ويقيس **ما كان سيصل إلى MQTT** (أو ما نُشِر فعلاً عبر
عميلٍ مُموَّه في وضع real) — لا فحصاً نصّيّاً:

* A1 — ``ACTUATOR_MODE=real`` وحده لا يُطلق أتمتة القواعد: ``FEATURE_AUTOMATION_RULES_ACTUATION``.
* A2 — القاعدة لا تحرّك صمّاماً خارج حقل المستشعر، والمفتاح يُستشار بحقل **الصمّام** من السجلّ.
* A3 — المستأجر/الحقل من السجلّ لا من الموضوع؛ ``value`` مفقودة تُتجاهَل؛ ``trigger_duration_sec`` يُطبَّق.
* A4 — مفردات أوامر واحدة تُترجَم إلى OPEN/CLOSE عند حدّ MQTT؛ المجهول يُرفَض قبل النشر.
* A5 — إعادة نشر الاسترداد تحمل نفس ``ts``/``id`` فيكشفها البرنامج الثابت مكرّرة.
* A7 — النشر QoS 1 بلا retain.
"""

from __future__ import annotations

import asyncio
import importlib.util
import json
import sys
import types
from datetime import UTC, date, datetime, time, timedelta
from pathlib import Path
from time import tzset
from unittest.mock import AsyncMock

import pytest

pytestmark = [pytest.mark.unit, pytest.mark.security]

SERVICE = Path(__file__).resolve().parent
ROOT = SERVICE.parents[1]
TENANT = "11111111-1111-1111-1111-111111111111"
OTHER_TENANT = "22222222-2222-2222-2222-222222222222"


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
    """``actuator_runtime`` محمَّلاً بنسخةٍ معزولة (لا تلوّث sys.modules للأجنحة الشقيقة)."""
    stubbed = _stub_missing_dependencies()
    monkeypatch.setenv("ACTUATOR_MODE", "simulation")
    monkeypatch.syspath_prepend(str(SERVICE))
    monkeypatch.syspath_prepend(str(ROOT))
    saved = {k: sys.modules.get(k) for k in ("actuator_runtime", "routers", "routers.commands")}
    for name in saved:
        sys.modules.pop(name, None)
    try:
        spec = importlib.util.spec_from_file_location(
            "actuator_runtime", SERVICE / "actuator_runtime.py"
        )
        mod = importlib.util.module_from_spec(spec)
        sys.modules["actuator_runtime"] = mod
        spec.loader.exec_module(mod)
        mod._dedup_last_fired.clear()
        getattr(mod, "_trigger_since", {}).clear()
        monkeypatch.setattr(mod, "ACTUATOR_IDEMPOTENCY_MODE", "local")
        yield mod
    finally:
        for name in ("actuator_runtime", "routers", "routers.commands"):
            sys.modules.pop(name, None)
        for name, value in saved.items():
            if value is not None:
                sys.modules[name] = value
        for name in stubbed:
            sys.modules.pop(name, None)


# ── قاعدة بيانات صناعيّة: قواعد + سجلّ أجهزة (iot_devices) ────────────────
class _Conn:
    """RLS محاكى: ``set_config(..., true)`` محلّيّ للمعاملة، فخارجها لا سياق مستأجر."""

    def __init__(self, db: _DB) -> None:
        self._db = db
        self._tenant: str | None = None
        self._in_tx = False

    def transaction(self, **_options):
        conn = self

        class _Tx:
            async def __aenter__(self):
                conn._in_tx = True
                return self

            async def __aexit__(self, *_exc):
                conn._in_tx, conn._tenant = False, None
                return False

        return _Tx()

    async def execute(self, sql, *args):
        if "set_config('app.current_tenant'" in sql:
            if self._in_tx:
                self._tenant = args[0]
        elif "UPDATE automation_rules" in sql:
            self._db.counter_updates.append((self._tenant, args))
        return "OK"

    async def fetch(self, sql, *args):
        self._db.rule_queries.append((sql, args))
        self._db.rule_query_tenants.append(self._tenant)
        tenant, sensor = args[0], args[1]
        field = args[2] if len(args) > 2 else None
        out = []
        for r in self._db.rules:
            # automation_rules تحت FORCE RLS: بلا app.current_tenant لا صفوف (v9/v206).
            if r["_tenant"] != self._tenant:
                continue
            if r["_tenant"] != tenant or r["_sensor"] != sensor:
                continue
            if "field_id IS NULL OR field_id = $3" in sql and r["_field"] not in (None, field):
                continue
            out.append(r)
        return out

    async def fetchrow(self, sql, *args):
        row = self._db.devices.get(args[0])
        # RLS محاكى: سياق المستأجر يُخفي صفوف غيره (كما تفعل السياسة الحقيقيّة).
        if row is not None and self._tenant is not None and row["tenant_id"] != self._tenant:
            return None
        return row

    async def fetchval(self, sql="", *args):
        if "farms" not in sql:
            return None
        if isinstance(self._db.timezone, Exception):
            raise self._db.timezone
        return self._db.timezone if (args, self._tenant) == (("field-9", TENANT), TENANT) else None


class _DB:
    def __init__(self) -> None:
        self.timezone: str | None | Exception = None  # of the farm field-9 stands on
        self.rules: list[dict] = []
        self.devices: dict[str, dict] = {}
        self.rule_queries: list = []
        self.rule_query_tenants: list = []
        self.counter_updates: list = []

    def acquire(self):
        db = self

        class _Ctx:
            async def __aenter__(self):
                return _Conn(db)

            async def __aexit__(self, *_exc):
                return False

        return _Ctx()


def _rule(device="valve-a", *, field=None, duration=0, threshold=10, tenant=TENANT):
    return {
        "_tenant": tenant,
        "_sensor": "soil_moisture",
        "_field": field,
        "rule_id": f"rule-{device}",
        "trigger_operator": ">",
        "trigger_threshold": threshold,
        "trigger_duration_sec": duration,
        "action_device": device,
        "action_command": "open",
        # ACTUATOR-OPEN-WITHOUT-DURATION-01: a legitimate opening rule carries a bounded duration;
        # one without it is refused before the registry, the switch, the queue and the broker.
        "action_payload": {"duration_sec": 600},
        "max_daily_runs": None,
        "cooldown_sec": 0,
        "last_triggered": None,
        "today_run_count": 0,
        "last_reset_date": None,
        "time_window_start": None,
        "time_window_end": None,
        "days_of_week": None,
    }


def _device(device_id, *, tenant=TENANT, field="field-9", kind="actuator"):
    return {"device_id": device_id, "tenant_id": tenant, "type": kind, "field_id": field}


class _Trace:
    def __init__(self) -> None:
        self.mqtt: list[tuple] = []
        self.killswitch: list[tuple] = []
        self.logs: list[tuple] = []
        self.halts: dict = {}

    async def send(self, device_id, command, payload, **kw):
        self.mqtt.append((device_id, command, kw))
        return True

    async def ks(self, _conn, tenant_id, *, field_id=None, valve_id=None, command=None):
        self.killswitch.append((tenant_id, field_id, valve_id))
        return self.halts.get((field_id, valve_id), (False, None))

    async def log(self, **kw):
        self.logs.append((kw["device_id"], kw["command"], kw["status"]))


@pytest.fixture
def wired(act, monkeypatch):
    db = _DB()
    trace = _Trace()
    db.devices["valve-a"] = _device("valve-a")
    db.devices["sensor-1"] = _device("sensor-1", kind="soil_moisture")
    db.rules.append(_rule())
    monkeypatch.setattr(act, "_pool", db)
    monkeypatch.setattr(act, "send_mqtt_command", trace.send)
    monkeypatch.setattr(act, "is_actuation_halted", trace.ks)
    monkeypatch.setattr(act, "log_command", trace.log)
    monkeypatch.setattr(act, "record_command_queued", AsyncMock(return_value=True))
    monkeypatch.setattr(act, "FEATURE_AUTOMATION_RULES_ACTUATION", "true")
    return act, db, trace


def _telemetry(device_id="sensor-1", value=42.0, **extra):
    body = {"device_id": device_id, **extra}
    if value is not None:
        body["value"] = value
    return json.dumps(body).encode()


# ══ A1 ═══════════════════════════════════════════════════════════════════
def test_a1_rules_do_not_fire_without_the_automation_flag_even_in_real_mode(wired, monkeypatch):
    act, _db, trace = wired
    monkeypatch.setattr(act, "ACTUATOR_MODE", "real")
    monkeypatch.setattr(act, "FEATURE_AUTOMATION_RULES_ACTUATION", None)

    asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))

    assert trace.mqtt == [], "ACTUATOR_MODE=real وحده أطلق أتمتة القواعد"


def test_a1_listener_does_not_subscribe_without_the_flag(act, monkeypatch):
    class _Boom:
        def __init__(self, *_a, **_k):
            raise AssertionError("المستمع اتّصل بالوسيط والعلم معطّل")

    monkeypatch.setattr(act, "ACTUATOR_MODE", "real")
    monkeypatch.setattr(act, "FEATURE_AUTOMATION_RULES_ACTUATION", None)
    monkeypatch.setattr(act, "MQTTClient", _Boom)

    # محدودٌ زمنيّاً: المستمع بلا بوّابة يدخل حلقة إعادة اتّصال لا تنتهي.
    assert asyncio.run(asyncio.wait_for(act.mqtt_sensor_listener(), timeout=2)) is None


def test_a1_flag_on_lets_a_legitimate_rule_fire(wired):
    act, _db, trace = wired
    asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))
    assert [(d, c) for d, c, _ in trace.mqtt] == [("valve-a", "open")]


# ══ A2 ═══════════════════════════════════════════════════════════════════
def test_a2_rule_query_is_scoped_by_the_sensor_field(wired):
    act, db, trace = wired
    db.rules[:] = [_rule(field="field-other")]

    asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))

    assert trace.mqtt == []
    sql, args = db.rule_queries[-1]
    assert "field_id IS NULL OR field_id = $3" in sql and args[2] == "field-9"


def test_a2_rule_cannot_open_a_valve_in_another_field(wired):
    act, db, trace = wired
    db.devices["valve-a"] = _device("valve-a", field="field-B")

    out = asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))

    assert trace.mqtt == [], "مستشعر حقل field-9 فتح صمّاماً في field-B"
    assert out[0]["rejected"] == "device_field_mismatch"
    assert trace.logs == [("valve-a", "open", "rejected")]


@pytest.mark.parametrize(
    ("record", "reason"),
    [
        (None, "device_not_found"),
        (_device("valve-a", tenant=OTHER_TENANT), "device_tenant_mismatch"),
        (_device("valve-a", kind="water_meter"), "device_not_actuator"),
        (_device("valve-a", field=None), "device_field_mismatch"),
    ],
)
def test_a2_valve_gate_fails_closed(act, record, reason):
    assert act._rule_valve_gate(record, tenant_id=TENANT, sensor_field_id="field-9") == (
        False,
        reason,
    )


def test_a2_killswitch_is_consulted_with_the_valves_registry_field(wired):
    act, _db, trace = wired
    trace.halts[("field-9", "valve-a")] = (True, "إيقاف الحقل")

    asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))

    assert trace.killswitch == [(TENANT, "field-9", "valve-a")]
    assert trace.mqtt == []


def test_a2_registry_failure_blocks_the_rule(wired, monkeypatch):
    act, _db, trace = wired

    async def _down(*_a, **_k):
        raise RuntimeError("db down")

    monkeypatch.setattr(act, "_registry_device", _down)
    out = asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))
    assert trace.mqtt == [] and out[0]["rejected"] == "device_registry_error"


# ══ A3 ═══════════════════════════════════════════════════════════════════
def test_a3_spoofed_topic_tenant_cannot_trigger_another_tenants_rules(wired):
    """عميلٌ على الوسيط ينشر على موضوع مستأجر آخر بجهازٍ ليس له ⇒ رفض، لا ريّ."""
    act, db, trace = wired
    db.rules.append(_rule("valve-b", tenant=OTHER_TENANT))
    db.devices["valve-b"] = _device("valve-b", tenant=OTHER_TENANT)

    topic = f"sahool/{OTHER_TENANT}/field-9/telemetry/soil_moisture"
    asyncio.run(act._handle_telemetry_message(topic, _telemetry("sensor-1")))

    assert trace.mqtt == [], "موضوعٌ مزوَّر أطلق ريّاً لمستأجر آخر"
    assert db.rule_queries == []


def test_a3_topic_field_mismatch_is_rejected(wired):
    act, db, trace = wired
    topic = f"sahool/{TENANT}/field-other/telemetry/soil_moisture"
    asyncio.run(act._handle_telemetry_message(topic, _telemetry("sensor-1")))
    assert trace.mqtt == [] and db.rule_queries == []


def test_a3_unregistered_or_anonymous_source_is_rejected(wired):
    act, db, trace = wired
    topic = f"sahool/{TENANT}/field-9/telemetry/soil_moisture"
    asyncio.run(act._handle_telemetry_message(topic, _telemetry("ghost")))
    asyncio.run(act._handle_telemetry_message(topic, json.dumps({"value": 42}).encode()))
    assert trace.mqtt == [] and db.rule_queries == []


def test_a3_registry_attested_reading_fires_with_registry_scope(wired):
    act, db, trace = wired
    topic = f"sahool/{TENANT}/field-9/telemetry/soil_moisture"
    asyncio.run(act._handle_telemetry_message(topic, _telemetry("sensor-1")))
    assert [(d, c) for d, c, _ in trace.mqtt] == [("valve-a", "open")]
    assert db.rule_queries[-1][1] == (TENANT, "soil_moisture", "field-9")


def test_aa03_rule_read_and_counter_update_run_under_the_tenant_rls_context(wired):
    """AA-03: ``WHERE tenant_id`` لا يضبط سياق RLS؛ القراءة والعدّاد يحتاجان معاملة المستأجر."""
    act, db, trace = wired
    db.rules.append(_rule("valve-b", tenant=OTHER_TENANT))
    db.devices["valve-b"] = _device("valve-b", tenant=OTHER_TENANT)

    asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))

    assert [(d, c) for d, c, _ in trace.mqtt] == [("valve-a", "open")]
    assert db.rule_query_tenants == [TENANT]
    ((asked_as, (rule, owner, _day)),) = db.counter_updates
    assert (asked_as, rule, owner) == (TENANT, "rule-valve-a", TENANT)


def test_a3_missing_value_is_ignored_not_treated_as_zero(wired):
    """قاعدة «< 20 ⇒ ريّ»: قيمةٌ مفقودة كانت تُقرأ 0 فتُطلِق الريّ."""
    act, db, trace = wired
    db.rules[:] = [{**_rule(), "trigger_operator": "<", "trigger_threshold": 20}]
    topic = f"sahool/{TENANT}/field-9/telemetry/soil_moisture"

    for raw in (_telemetry(value=None), _telemetry(value="n/a"), _telemetry(value=True)):
        asyncio.run(act._handle_telemetry_message(topic, raw))

    assert trace.mqtt == []
    assert act._reading_value({"value": float("nan")}) is None
    assert act._reading_value({"value": "12.5"}) == 12.5


def test_a3_trigger_duration_requires_a_sustained_condition(wired, monkeypatch):
    act, db, trace = wired
    db.rules[:] = [_rule(duration=600)]
    clock = {"t": 1000.0}
    monkeypatch.setattr(act.time, "monotonic", lambda: clock["t"])

    asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))
    assert trace.mqtt == [], "أُطلِق قبل أن يدوم الشرط trigger_duration_sec"

    clock["t"] += 300
    asyncio.run(act.evaluate_rules("soil_moisture", 5.0, TENANT, "field-9"))  # ينقض الشرط
    clock["t"] += 400
    asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))
    assert trace.mqtt == [], "قراءةٌ ناقضة لم تُصفّر نافذة الاستمرار"

    clock["t"] += 600
    asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))
    assert [(d, c) for d, c, _ in trace.mqtt] == [("valve-a", "open")]


def _closing(rule, command="close"):
    return {**rule, "action_command": command, "action_payload": {}}


@pytest.mark.parametrize(
    ("gaps", "opens"),
    [
        ((3600,), False),  # two readings an hour apart are not ten dry minutes
        ((600,), True),
        ((200, 200, 200), True),
        ((3600, 200, 200, 200), True),  # counted again from the reading that ended the silence
        ((300, 901, 300), False),
        ((601,), True),  # a sensor of the rule's own period, a second late
        ((900,), True),
        ((901,), False),
    ],
)
def test_a3_a_silence_is_not_a_sustained_condition_for_an_opening(wired, monkeypatch, gaps, opens):
    act, db, trace = wired
    clock = {"t": 1000.0}
    monkeypatch.setattr(act.time, "monotonic", lambda: clock["t"])

    def run(rule):
        trace.mqtt.clear()
        act._trigger_since.clear()
        db.rules[:] = [rule]
        asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))
        for gap in gaps:
            clock["t"] += gap
            asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))
        return [(d, c) for d, c, _ in trace.mqtt]

    assert run(_rule(duration=600)) == ([("valve-a", "open")] if opens else [])
    # A close is never held back by readings that did not come.
    for command in ("close", "CLOSE ", "off", "stop_irrigation"):
        assert run(_closing(_rule(duration=600), command)), command


# Monday 28 December 2026 is weekday 0.
@pytest.mark.parametrize(
    ("window", "days", "now", "day"),
    [
        (("22:00", "06:00"), None, "2026-12-28T21:59:00", None),
        (("22:00", "06:00"), None, "2026-12-28T22:00:00", "2026-12-28"),
        (("22:00", "06:00"), None, "2026-12-29T02:00:00", "2026-12-28"),
        (("22:00", "06:00"), None, "2026-12-29T06:00:00", "2026-12-28"),
        (("22:00", "06:00"), None, "2026-12-29T06:01:00", None),
        (("22:00", "06:00"), [0], "2026-12-29T02:00:00", "2026-12-28"),  # Monday's night
        (("22:00", "06:00"), [1], "2026-12-29T02:00:00", None),
        (("22:00", "06:00"), [1], "2026-12-29T23:00:00", "2026-12-29"),
        (("08:00", "10:00"), None, "2026-12-28T09:00:00", "2026-12-28"),
        (("08:00", "10:00"), None, "2026-12-28T02:00:00", None),
        (("08:00", "10:00"), [1], "2026-12-28T09:00:00", None),
        ((None, None), [0], "2026-12-28T02:00:00", "2026-12-28"),
    ],
)
@pytest.mark.parametrize("closing", [False, True])
def test_a_window_over_midnight_belongs_to_the_day_it_opened_on(
    wired, monkeypatch, window, days, now, day, closing
):
    """``start <= now <= end`` is never true from 22:00 to 06:00: such a rule never ran."""
    act, db, trace = wired
    moment = datetime.fromisoformat(now).replace(tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment

    monkeypatch.setattr(act, "datetime", Clock)
    start, end = (time.fromisoformat(t) if t else None for t in window)
    row = {**_rule(), "time_window_start": start, "time_window_end": end, "days_of_week": days}
    db.rules[:] = [_closing(row) if closing else row]
    asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))
    if closing:  # hours and days hold back an opening only (owner, 2026-12-28)
        day = str(moment.date())
    assert bool(trace.mqtt) is (day is not None)
    assert [str(args[-1]) for _, args in db.counter_updates] == ([day] if day else [])

    # One night has one daily limit, on both sides of midnight.
    for last_day in {str(moment.date()), str(moment.date() - timedelta(days=1))}:
        trace.mqtt.clear()
        act._dedup_last_fired.clear()
        counted = {"last_reset_date": date.fromisoformat(last_day), "today_run_count": 1}
        db.rules[:] = [{**db.rules[0], **counted, "max_daily_runs": 1}]
        asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))
        assert bool(trace.mqtt) is (closing or (day is not None and last_day < day))


def _clocked(act, db, monkeypatch, utc: str, rule: dict, timezone="Asia/Aden") -> None:
    moment = datetime.fromisoformat(utc).replace(tzinfo=UTC)

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return moment.astimezone(tz) if tz else pytest.fail("the clock of the server was read")

    monkeypatch.setattr(act, "datetime", Clock)
    act._dedup_last_fired.clear()
    act._rule_rejection_logged.clear()
    db.timezone, db.rules[:] = timezone, [rule]
    db.counter_updates.clear()


def _hours(start, end, *, basis="farm_local", days=None, closing=False) -> dict:
    row = _rule() | {
        "time_basis": basis,
        "time_window_start": time.fromisoformat(start),
        "time_window_end": time.fromisoformat(end),
        "days_of_week": days,
    }
    return _closing(row) if closing else row


@pytest.fixture
def server(request, monkeypatch):
    """The service runs on a machine set to another time zone."""
    with monkeypatch.context() as patch:
        patch.setenv("TZ", request.param)
        tzset()
        yield request.param
    tzset()


@pytest.mark.parametrize(
    ("window", "days", "utc", "day"),
    [
        # The owner's example: six in the morning in Yemen is three in the morning UTC.
        (("06:00", "07:00"), None, "2026-12-28T02:59:59", None),
        (("06:00", "07:00"), None, "2026-12-28T03:00:00", "2026-12-28"),
        (("06:00", "07:00"), None, "2026-12-28T04:00:00", "2026-12-28"),
        (("06:00", "07:00"), None, "2026-12-28T06:00:00", None),
        # Monday's night, which ends at 03:00 UTC on Tuesday.
        (("22:00", "06:00"), [0], "2026-12-28T18:59:59", None),
        (("22:00", "06:00"), [0], "2026-12-28T19:00:00", "2026-12-28"),
        (("22:00", "06:00"), [0], "2026-12-28T21:30:00", "2026-12-28"),
        (("22:00", "06:00"), [0], "2026-12-29T03:00:00", "2026-12-28"),
        (("22:00", "06:00"), [0], "2026-12-29T03:00:01", None),
        (("22:00", "06:00"), [1], "2026-12-28T21:30:00", None),
        # Half past midnight on Tuesday in Yemen is still Monday in UTC.
        (("00:00", "01:00"), [1], "2026-12-28T21:30:00", "2026-12-29"),
        (("00:00", "01:00"), [0], "2026-12-28T21:30:00", None),
    ],
)
@pytest.mark.parametrize("closing", [False, True])
@pytest.mark.parametrize("server", ["America/New_York", "Asia/Tokyo"], indirect=True)
def test_the_hours_and_days_of_a_rule_are_those_of_its_farm(
    wired, monkeypatch, window, days, utc, day, closing, server
):
    act, db, trace = wired
    _clocked(act, db, monkeypatch, utc, _hours(*window, days=days, closing=closing))
    if closing:
        day = utc[:10]
    asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))
    assert bool(trace.mqtt) is (day is not None)
    assert [str(args[-1]) for _, args in db.counter_updates] == ([day] if day else [])


def test_a_day_of_the_farm_has_one_daily_limit(wired, monkeypatch):
    """It begins at the farm's midnight, 21:00 UTC in Yemen, not at midnight UTC."""
    act, db, trace = wired
    for utc, runs in (("2026-12-28T20:59:00", 0), ("2026-12-28T21:00:00", 1)):
        rule = _hours("00:00", "23:59:59.999999") | {
            "max_daily_runs": 1,
            "today_run_count": 1,
            "last_reset_date": date(2026, 12, 28),
        }
        _clocked(act, db, monkeypatch, utc, rule)
        asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))
        assert len(trace.mqtt) == runs, utc


@pytest.mark.parametrize("basis", ["utc", None])  # None: the database has no such column yet
@pytest.mark.parametrize("timezone", ["Asia/Aden", None, "nowhere"])
def test_a_rule_nobody_converted_keeps_its_hours(wired, monkeypatch, basis, timezone):
    act, db, trace = wired
    for utc, sent in (("2026-12-28T03:30:00", 0), ("2026-12-28T06:30:00", 1)):
        rule = _hours("06:00", "07:00", basis=basis)
        if basis is None:
            del rule["time_basis"]
        _clocked(act, db, monkeypatch, utc, rule, timezone)
        asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))
        assert len(trace.mqtt) == sent


# Berlin: on 28 March 2027 the hour from 02:00 does not exist, and 03:00 is 01:00 UTC; on
# 31 October 2027 it comes twice, from 00:00 and from 01:00 UTC.
@pytest.mark.parametrize(
    ("window", "utc", "opens"),
    [
        # The hour that comes twice: the rule runs in the first one only.
        (("02:15", "02:45"), "2027-10-31T00:14:59", False),
        (("02:15", "02:45"), "2027-10-31T00:30:00", True),
        (("02:15", "02:45"), "2027-10-31T00:50:00", False),
        (("02:15", "02:45"), "2027-10-31T01:30:00", False),
        # Longer hours lose the second one as well: as much time to open in as on other days.
        (("02:30", "04:00"), "2027-10-31T00:45:00", True),
        (("02:30", "04:00"), "2027-10-31T01:00:00", False),
        (("02:30", "04:00"), "2027-10-31T01:45:00", False),
        (("02:30", "04:00"), "2027-10-31T02:00:00", True),
        (("22:00", "06:00"), "2027-10-31T01:30:00", False),
        (("02:30", "04:00"), "2027-10-31T03:00:00", True),
        (("02:30", "04:00"), "2027-10-31T03:00:01", False),
        # The hour that is skipped: nothing opens at another hour in its place.
        (("02:15", "02:45"), "2027-03-28T00:59:59", False),
        (("02:15", "02:45"), "2027-03-28T01:00:00", False),
        (("02:15", "02:45"), "2027-03-28T01:30:00", False),
        (("01:30", "03:30"), "2027-03-28T00:30:00", True),
        (("01:30", "03:30"), "2027-03-28T01:30:00", True),
        (("01:30", "03:30"), "2027-03-28T01:30:01", False),
        # Six in the morning stays six in the morning, one hour UTC apart.
        (("06:00", "07:00"), "2027-03-27T05:30:00", True),
        (("06:00", "07:00"), "2027-03-28T04:30:00", True),
        (("06:00", "07:00"), "2027-03-28T05:30:00", False),
        (("22:00", "06:00"), "2027-03-28T04:00:00", True),
        (("22:00", "06:00"), "2027-03-28T04:00:01", False),
    ],
)
def test_the_two_days_a_year_the_clock_is_moved(wired, monkeypatch, window, utc, opens):
    act, db, trace = wired
    for closing, sent in ((False, opens), (True, True)):
        trace.mqtt.clear()
        _clocked(act, db, monkeypatch, utc, _hours(*window, closing=closing), "Europe/Berlin")
        asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))
        assert bool(trace.mqtt) is sent, closing


@pytest.mark.parametrize(
    ("timezone", "reason"),
    [
        (None, "farm_timezone_missing"),
        ("", "farm_timezone_missing"),
        ("Asia/Nowhere", "farm_timezone_invalid"),
        ("America/Argentina", "farm_timezone_invalid"),
        ("Asia/../Asia/Aden", "farm_timezone_invalid"),
        ("/usr/share/zoneinfo/Asia/Aden", "farm_timezone_invalid"),
        ("+03:00", "farm_timezone_invalid"),
        # Names of the same folder that are no farm's clock; the second is the server's own.
        ("UTC", "farm_timezone_invalid"),
        ("localtime", "farm_timezone_invalid"),
        ("Etc/GMT-3", "farm_timezone_invalid"),
        ("posix/Asia/Aden", "farm_timezone_invalid"),
        (OSError("the database went away"), "farm_timezone_unreadable"),
    ],
)
@pytest.mark.parametrize("window", [("06:00", "07:00"), None])
def test_without_the_clock_of_the_farm_nothing_opens_and_every_close_goes_out(
    wired, monkeypatch, timezone, reason, window
):
    act, db, trace = wired
    spent = {"max_daily_runs": 1, "today_run_count": 1, "last_reset_date": date(2026, 12, 28)}
    for closing in (False, True):
        rule = _hours(*(window or ("06:00", "07:00")), days=[4], closing=closing) | spent
        if window is None:
            rule |= {"time_window_start": None, "time_window_end": None, "days_of_week": None}
        _clocked(act, db, monkeypatch, "2026-12-28T12:00:00", rule, timezone)
        [told] = asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))
        assert (told.get("rejected"), told["sent"]) == (
            (None, True) if closing else (reason, False)
        )
    assert [(command, status) for _, command, status in trace.logs] == [
        ("open", "rejected"),
        ("close", "sent"),
    ]
    assert [command for _, command, _ in trace.mqtt] == ["close"]


def test_the_cooldown_of_a_rule_holds_back_an_opening_only(wired, monkeypatch):
    act, db, trace = wired
    for closing in (False, True):
        for ago, sent in ((299, closing), (300, True)):
            trace.mqtt.clear()
            now = datetime(2026, 12, 28, 12, tzinfo=UTC)
            rule = {**_rule(), "cooldown_sec": 300, "last_triggered": now - timedelta(seconds=ago)}
            rule = _closing(rule) if closing else rule
            _clocked(act, db, monkeypatch, "2026-12-28T12:00:00", rule)
            asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))
            assert bool(trace.mqtt) is sent, (closing, ago)


@pytest.mark.parametrize(
    ("utc", "ago", "cooldown", "opens"),
    [
        # Berlin's clock goes from 01:59:30 to 03:00:30 in one minute, ...
        ("2027-03-28T01:00:30", 60, 61, False),
        ("2027-03-28T01:00:30", 60, 60, True),
        # ... and from 02:10 to 03:00, fifty minutes later by the wall, in an hour and fifty.
        ("2027-10-31T02:00:00", 6600, 6600, True),
        ("2027-10-31T02:00:00", 6600, 6601, False),
        # The farm's midnight ends the day's count, not the cooldown.
        ("2027-06-01T22:00:00", 60, 61, False),
    ],
)
def test_the_cooldown_counts_the_seconds_that_passed(wired, monkeypatch, utc, ago, cooldown, opens):
    """Case of the draft 2219: elapsed time, whatever the farm's wall clock says."""
    act, db, trace = wired
    last = datetime.fromisoformat(utc).replace(tzinfo=UTC) - timedelta(seconds=ago)
    rule = _hours("00:00", "23:59:59.999999") | {"cooldown_sec": cooldown, "last_triggered": last}
    _clocked(act, db, monkeypatch, utc, rule, "Europe/Berlin")
    asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))
    assert bool(trace.mqtt) is opens


def test_a_missing_zone_is_told_while_the_rule_is_cooling_down_too(wired, monkeypatch):
    act, db, trace = wired
    now = datetime(2026, 12, 28, 12, tzinfo=UTC)
    rule = _hours("00:00", "23:59") | {"cooldown_sec": 300, "last_triggered": now}
    _clocked(act, db, monkeypatch, "2026-12-28T12:00:00", rule, timezone=None)
    [out] = asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))
    assert out["rejected"] == "farm_timezone_missing" and trace.mqtt == []


@pytest.mark.parametrize("basis", ["utc", "farm_local"])
def test_a_close_never_asks_for_the_clock_of_the_farm(wired, monkeypatch, basis):
    """So neither a slow nor a locked farms table can keep it waiting."""
    act, db, trace = wired
    monkeypatch.setattr(act, "_field_clock", lambda *_: pytest.fail("the farm was read"))
    rule = _hours("06:00", "07:00", days=[4], basis=basis, closing=True)
    _clocked(act, db, monkeypatch, "2026-12-28T12:00:00", rule)
    asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))
    assert [command for _, command, _ in trace.mqtt] == ["close"]


# ══ A4 ═══════════════════════════════════════════════════════════════════
@pytest.mark.parametrize(
    ("command", "payload", "wire"),
    [
        ("open", {"duration_sec": 60}, "OPEN"),
        ("open_valve", {"duration_sec": 600}, "OPEN"),
        ("irrigate", {"duration_sec": 900}, "OPEN"),
        ("start", {"duration_sec": 60}, "OPEN"),
        ("close", {}, "CLOSE"),
        ("CLOSE_VALVE", {}, "CLOSE"),
        ("stop", {}, "CLOSE"),
    ],
)
def test_a4_platform_commands_map_to_the_firmware_vocabulary(act, command, payload, wire):
    assert act._to_firmware_wire(command, payload) == (wire, "ok")


@pytest.mark.parametrize(
    ("command", "payload", "reason"),
    [
        ("pulse", {}, "unknown_command:pulse"),
        ("", {}, "unknown_command:-"),
        ("irrigate", {"amount_mm": 12.0}, "dose_command_requires_duration_sec"),
        # ACTUATOR-OPEN-WITHOUT-DURATION-01: كلُّ OPEN بلا مدّة — لا `irrigate` وحده.
        ("open", {}, "open_command_requires_duration_sec"),
        ("open_valve", {}, "open_command_requires_duration_sec"),
        ("on", {}, "open_command_requires_duration_sec"),
        ("start", {}, "open_command_requires_duration_sec"),
        ("start_irrigation", None, "open_command_requires_duration_sec"),
        ("open", {"duration_sec": None}, "open_command_requires_duration_sec"),
        ("open_valve", {"duration_sec": 0}, "invalid_duration_sec"),
        ("open_valve", {"duration_sec": 0.0}, "invalid_duration_sec"),
        ("open_valve", {"duration_sec": float("nan")}, "invalid_duration_sec"),
        ("open_valve", {"duration_sec": -5}, "invalid_duration_sec"),
        ("open_valve", {"duration_sec": "abc"}, "invalid_duration_sec"),
        ("open_valve", {"duration_sec": "600"}, "invalid_duration_sec"),
        ("open_valve", {"duration_sec": float("inf")}, "invalid_duration_sec"),
        ("open_valve", {"duration_sec": True}, "invalid_duration_sec"),
        ("open_valve", {"duration_sec": 7200}, "duration_exceeds_device_max"),
        # `duration_sec` كنسيّ: الدقائق وحدها لا تُخمَّن ثوانيها ولا تصير سقف 30 دقيقة.
        ("open", {"duration_minutes": 10}, "non_canonical_duration_field:duration_minutes"),
        ("open_valve", {"duration_min": 30}, "non_canonical_duration_field:duration_min"),
        ("start", {"durationMinutes": 5}, "non_canonical_duration_field:durationMinutes"),
        ("irrigate", {"minutes": 5}, "non_canonical_duration_field:minutes"),
        ("on", {"duration_seconds": 60}, "non_canonical_duration_field:duration_seconds"),
        # مدّتان متعارضتان ⇒ رفضٌ بسببٍ مميَّز، لا اختيارُ إحداهما.
        ("open", {"duration_sec": 60, "duration_minutes": 10}, "conflicting_duration_fields"),
        ("open_valve", {"duration_sec": 600, "duration_min": "10"}, "conflicting_duration_fields"),
        ("open", {"duration_sec": 60, "duration_seconds": 61}, "conflicting_duration_fields"),
        # An invalid duration_sec beside a non-canonical field is refused as invalid,
        # never accepted because the second field happens to be well formed.
        ("open", {"duration_sec": "abc", "duration_minutes": 10}, "invalid_duration_sec"),
        ("open_valve", {"duration_sec": True, "duration_min": 1}, "invalid_duration_sec"),
        # NaN is a float, so it reaches the comparison and equals nothing: still refused,
        # with the conflict reason (the OPEN never reaches the firmware either way).
        (
            "start",
            {"duration_sec": float("nan"), "duration_seconds": 60},
            "conflicting_duration_fields",
        ),
    ],
)
def test_a4_unmappable_commands_are_rejected(act, command, payload, reason):
    assert act._to_firmware_wire(command, payload) == (None, reason)


@pytest.mark.parametrize(
    ("command", "payload", "wire"),
    [
        # مدّةٌ ثانيةٌ تطابق `duration_sec` تماماً ليست تعارضاً.
        ("open_valve", {"duration_sec": 600, "duration_minutes": 10}, "OPEN"),
        ("open", {"duration_sec": 90, "duration_min": 1.5}, "OPEN"),
        # الإغلاق لا يُحجَب بحقل مدّةٍ زائد: هو الحالة الآمنة.
        ("close", {"duration_minutes": 10}, "CLOSE"),
        ("stop_irrigation", {"duration_sec": 60, "duration_minutes": 99}, "CLOSE"),
    ],
)
def test_matching_or_irrelevant_duration_fields_are_not_refused(act, command, payload, wire):
    assert act._to_firmware_wire(command, payload) == (wire, "ok")


class _FakeMQTT:
    published: list[tuple] = []
    opened = 0

    def __init__(self, *_a, **_k):
        type(self).opened += 1

    async def __aenter__(self):
        return self

    async def __aexit__(self, *_exc):
        return False

    async def publish(self, topic, message, qos=0, retain=False):
        type(self).published.append((topic, json.loads(message), qos, retain))


@pytest.fixture
def real_mqtt(act, monkeypatch):
    _FakeMQTT.published = []
    _FakeMQTT.opened = 0
    monkeypatch.setattr(act, "ACTUATOR_MODE", "real")
    monkeypatch.setattr(act, "MQTTClient", _FakeMQTT)
    # R-C2: these cases measure the A4/A5/A7 wire vocabulary on a **legacy v1** unit, which is
    # only signed while listed in ACTUATOR_LEGACY_V1_DEVICES. v2 is covered by
    # test_cmd_signing_v2.py (a device not listed gets nothing without CMD_HMAC_MASTER_KEY).
    monkeypatch.setenv("CMD_HMAC_SECRET", "s" * 32)
    monkeypatch.setenv("ACTUATOR_LEGACY_V1_DEVICES", f"{TENANT}:valve-a")
    monkeypatch.delenv("CMD_HMAC_MASTER_KEY", raising=False)
    # The allowlist is keyed by tenant and device (review of #1386, M1), and every production
    # caller passes the tenant, so these direct calls pass it too.
    send = act.send_mqtt_command

    async def _send_with_tenant(*args, **kwargs):
        kwargs.setdefault("tenant_id", TENANT)
        return await send(*args, **kwargs)

    monkeypatch.setattr(act, "send_mqtt_command", _send_with_tenant)
    return act


def test_a4_real_publish_carries_the_firmware_command_signed_on_the_wire(real_mqtt):
    import hashlib
    import hmac

    act = real_mqtt
    assert asyncio.run(act.send_mqtt_command("valve-a", "open_valve", {"duration_sec": 600}))
    topic, msg, qos, retain = _FakeMQTT.published[0]
    assert topic == "sahool/actuator/valve-a/command"
    assert msg["cmd"] == "OPEN"
    assert msg["payload"]["duration_ms"] == 600_000
    expected = hmac.new(b"s" * 32, f"OPEN|{msg['ts']}|600000".encode(), hashlib.sha256).hexdigest()
    assert msg["sig"] == expected, "التوقيع ليس على صيغة السلك التي يتحقّق منها البرنامج الثابت"
    # A7: QoS 1 بلا retain.
    assert (qos, retain) == (1, False)


def test_a4_unknown_command_never_reaches_the_broker(real_mqtt):
    act = real_mqtt
    assert asyncio.run(act.send_mqtt_command("valve-a", "irrigate", {"amount_mm": 10})) is False
    assert asyncio.run(act.send_mqtt_command("valve-a", "pulse", {})) is False
    assert _FakeMQTT.opened == 0 and _FakeMQTT.published == []


def test_a4_simulation_does_not_claim_success_for_an_unknown_command(act):
    assert asyncio.run(act.send_mqtt_command("valve-a", "pulse", {})) is False
    assert asyncio.run(act.send_mqtt_command("valve-a", "open", {"duration_sec": 60})) is True


def test_an_open_without_duration_is_refused_before_any_publish_in_every_mode(act, real_mqtt):
    """ACTUATOR-OPEN-WITHOUT-DURATION-01: فتحٌ بلا مدّة لا يُنشَر ولا يُحاكى نجاحاً.

    كان يُقبَل (عدا ``irrigate``) فيبقى الصمّام مفتوحاً حتّى سقف البرنامج الثابت
    ``VALVE_MAX_OPEN_MS`` (30 دقيقة). والإغلاق — الحالة الآمنة — يُنشَر بلا مدّة.
    """
    for mode in ("real", "simulation"):
        _FakeMQTT.published = []
        act.ACTUATOR_MODE = mode
        for cmd in ("open", "open_valve", "on", "start", "start_irrigation"):
            assert asyncio.run(act.send_mqtt_command("valve-a", cmd, {})) is False, (mode, cmd)
        assert _FakeMQTT.published == [], mode
    act.ACTUATOR_MODE = "real"
    assert asyncio.run(act.send_mqtt_command("valve-a", "close", {})) is True
    assert _FakeMQTT.published[0][1]["cmd"] == "CLOSE"


def test_a_minutes_only_or_conflicting_open_is_refused_on_publish_and_dispatch(act, real_mqtt):
    """`duration_sec` كنسيّ: دقائق وحدها أو مدّتان متعارضتان ⇒ لا نشر ولا محاكاة ولا إرسال.

    المساران اللذان لا يمرّان بالموجّه اليدويّ — القواعد والتعويض (``send_mqtt_command``)
    وطلبُ التنفيذ المحكوم (``_plan_dispatch_execution``) — يرفضان بنفس السبب.
    """
    cases = (
        ({"duration_minutes": 10}, "non_canonical_duration_field:duration_minutes"),
        ({"duration_sec": 60, "duration_minutes": 10}, "conflicting_duration_fields"),
    )
    for payload, reason in cases:
        for mode in ("real", "simulation"):
            _FakeMQTT.published = []
            act.ACTUATOR_MODE = mode
            assert asyncio.run(act.send_mqtt_command("valve-a", "open_valve", payload)) is False
            assert _FakeMQTT.published == [], (mode, payload)
        item = {
            "command_payload": {
                "device_id": "valve-1",
                "command": "open_valve",
                "payload": payload,
                "risk_level": "low",
            }
        }
        assert act._plan_dispatch_execution(item, allowlist={"low"}) == (
            "unsupported_command",
            reason,
        )
    act.ACTUATOR_MODE = "real"
    _FakeMQTT.published = []
    payload = {"duration_sec": 600, "duration_minutes": 10}
    assert asyncio.run(act.send_mqtt_command("valve-a", "open_valve", payload)) is True
    assert _FakeMQTT.published[0][1]["payload"]["duration_ms"] == 600_000


def test_a4_dispatch_plan_refuses_unmappable_command_with_its_reason(act):
    item = {
        "command_payload": {
            "device_id": "valve-1",
            "command": "irrigate",
            "payload": {"amount_mm": 12.0},
            "risk_level": "low",
        }
    }
    assert act._plan_dispatch_execution(item, allowlist={"low"}) == (
        "unsupported_command",
        "dose_command_requires_duration_sec",
    )


def test_a4_manual_endpoint_rejects_unknown_command_before_any_work(act, monkeypatch):
    from fastapi import HTTPException

    sys.modules.pop("routers.commands", None)
    sys.modules.pop("routers", None)
    import routers.commands as router_mod

    touched: list[str] = []

    async def _auth(*_a, **_k):
        touched.append("authorize")
        return "field-9"

    monkeypatch.setattr(act, "FEATURE_MANUAL_ACTUATOR_COMMANDS", "true")
    monkeypatch.setattr(act, "_authorize_device_control", _auth)
    claims = {"tenant_id": TENANT, "role": "owner", "sub": "u1"}
    with pytest.raises(HTTPException) as exc:
        asyncio.run(
            router_mod.send_command(act.CommandRequest(device_id="v", command="pulse"), claims)
        )
    assert exc.value.status_code == 422
    assert exc.value.detail["reason"] == "unknown_command:pulse"
    assert touched == []


# ══ A5 ═══════════════════════════════════════════════════════════════════
def test_a5_republished_command_keeps_its_original_ts_and_id(real_mqtt):
    act = real_mqtt
    item = {
        "execution_request_id": "req-1",
        "requested_at": "2026-11-01T08:00:00.123456+00:00",
        "command_payload": {
            "device_id": "valve-a",
            "command": "open_valve",
            "payload": {"duration_sec": 600, "idempotency_key": "wtrcmd_1"},
        },
    }
    payload = item["command_payload"]["payload"]
    first = act._dispatch_wire_identity(item, payload, "req-1")
    # الاسترداد بعد إعادة تشغيل: نفس الطلب يعود من feed الاسترداد.
    again = act._dispatch_wire_identity(dict(item, claimed_at="later"), payload, "req-1")
    tag = __import__("hashlib").sha256(b"wtrcmd_1").hexdigest()[:12]
    assert first == again == ("wtrcmd_1", f"2026-11-01T08:00:00.123456+00:00~{tag}")

    for _ in range(2):
        asyncio.run(
            act.send_mqtt_command(
                "valve-a", "open_valve", payload, command_id=first[0], issued_at=first[1]
            )
        )
    (_, m1, _, _), (_, m2, _, _) = _FakeMQTT.published
    assert m1 == m2, "إعادة النشر غيّرت ts/التوقيع فلن يكشفها البرنامج الثابت مكرّرة"
    assert m1["ts"] == first[1] and m1["id"] == "wtrcmd_1"


def test_a5_dispatch_consumer_passes_the_stable_identity_to_the_publisher(act, monkeypatch):
    captured: list[dict] = []

    async def _send(device_id, command, payload, **kw):
        captured.append(kw)
        return True

    async def _halt(*_a, **_k):
        return False, None

    async def _device_ok(*_a, **_k):
        return True, "ok", "field-a"

    item = {
        "execution_request_id": "req-9",
        "requested_at": "2026-11-01T09:00:00+00:00",
        "target_id": "valve-a",
        "command_payload": {"device_id": "valve-a", "command": "close", "risk_level": "low"},
    }

    class _Resp:
        def __init__(self, code, body=None):
            self.status_code = code
            self._body = body or {}

        def json(self):
            return self._body

    async def _request(_client, method, path, _tenant, json_body=None):
        if "recovery" in path:
            return _Resp(200, {"items": [item]})
        if "state=queued" in path:
            return _Resp(200, {"items": []})
        return _Resp(200)

    class _P:
        def acquire(self):
            class _C:
                async def __aenter__(self):
                    return object()

                async def __aexit__(self, *_e):
                    return False

            return _C()

    monkeypatch.setattr(act, "_pool", _P())
    monkeypatch.setattr(act, "record_command_queued", AsyncMock(return_value=True))
    monkeypatch.setattr(act, "is_actuation_halted", _halt)
    monkeypatch.setattr(act, "_validate_dispatch_device", _device_ok)
    monkeypatch.setattr(act, "_decision_request", _request)
    monkeypatch.setattr(act, "send_mqtt_command", _send)
    monkeypatch.setattr(act, "ACTUATOR_DELIVERY_TOKEN_KEY", "k" * 32)

    asyncio.run(act.run_dispatch_consumer_once(None, TENANT, allowlist={"low"}))
    asyncio.run(act.run_dispatch_consumer_once(None, TENANT, allowlist={"low"}))

    tag = __import__("hashlib").sha256(b"req-9").hexdigest()[:12]
    # R-C2: the tenant is passed so the v2 signature binds it; the payload names no field, so
    # the publish uses the field the device registry just attested. The last moment an OPEN may
    # be handed over (ADR-0048) comes from the queue step of each cycle.
    assert all(isinstance(kw.pop("publish_by"), float) for kw in captured)
    assert (
        captured
        == [
            {
                "command_id": "req-9",
                "issued_at": f"2026-11-01T09:00:00+00:00~{tag}",
                "tenant_id": TENANT,
                "field_id": "field-a",
            }
        ]
        * 2
    )


def test_two_commands_from_one_transaction_get_distinct_firmware_ts(act):
    """A5 review: requested_at is the transaction start, shared by every row of that transaction.

    The firmware dedups on ts alone, so a CLOSE sharing the OPEN's ts was dropped as a
    duplicate. The ts now carries a per-command suffix, stays stable across a republish and
    fits the firmware's 96-byte HMAC buffer.
    """
    same_tx = "2026-11-01 09:00:00.123456+00:00"
    open_item = {"requested_at": same_tx, "command_payload": {"idempotency_key": "k-open"}}
    close_item = {"requested_at": same_tx, "command_payload": {"idempotency_key": "k-close"}}
    _, ts_open = act._dispatch_wire_identity(open_item, {}, "req-a")
    _, ts_close = act._dispatch_wire_identity(close_item, {}, "req-b")
    assert ts_open != ts_close
    assert act._dispatch_wire_identity(open_item, {}, "req-a")[1] == ts_open  # republish
    assert len("CLOSE|" + ts_close) < 96


def test_compensation_can_close_a_valve_opened_with_the_canonical_vocabulary(act):
    """A4 review: open_valve/start_irrigation/irrigate actuate now, so the saga must invert them."""
    for opened, wire in (
        ("open_valve", "OPEN"),
        ("start_irrigation", "OPEN"),
        ("irrigate", "OPEN"),
    ):
        assert act._to_firmware_wire(opened, {"duration_sec": 60})[0] == wire
        inverse = act._inverse_command(opened)
        assert inverse is not None, opened
        assert act._to_firmware_wire(inverse, {})[0] == "CLOSE", (opened, inverse)


def test_a7_the_signature_binds_the_duration_so_an_edit_invalidates_it(act):
    """مدّةٌ مُعدَّلة على الطريق تُبطِل التوقيع (كانت خارجه فتُمدَّد إلى سقف الأمان)."""
    import json as _json

    short = _json.loads(
        act._build_wire_message("OPEN", {"duration_sec": 60}, ts="t1", secret="s" * 32)
    )
    longer = _json.loads(
        act._build_wire_message("OPEN", {"duration_sec": 1800}, ts="t1", secret="s" * 32)
    )
    assert short["payload"]["duration_ms"] == 60_000
    assert longer["payload"]["duration_ms"] == 1_800_000
    assert short["sig"] != longer["sig"]


@pytest.mark.parametrize(
    ("payload", "expected"),
    [
        ({"duration_sec": 0.0004}, 1),  # دون الملّي ثانية ⇒ 1 لا 0 (0 يُعطِّل المؤقّت)
        ({"duration_sec": 0.0011}, 2),  # تقريبٌ لأعلى لا اقتطاع
        ({"duration_sec": 60}, 60_000),
        ({}, 0),
        ({"duration_sec": True}, 0),
        ({"duration_sec": "60"}, 0),
        ({"duration_sec": float("nan")}, 0),
    ],
)
def test_a7_wire_duration_is_whole_milliseconds_never_truncated_to_zero(act, payload, expected):
    assert act._wire_duration_ms(payload) == expected


# ══ تكرارُ OPEN لا يُعيد التشغيل ولا يُمدِّد المدّة (idempotency) ═══════════════
def test_a_repeated_rule_open_with_a_longer_duration_is_not_refired(wired, monkeypatch):
    """مفتاحُ إزالة التكرار (مستأجِر، حقل، جهاز، أمر) لا يحمل المدّة عمداً.

    فإعادةُ إطلاق القاعدة نفسها ضمن النافذة — ولو بمدّةٍ أطول — لا تُنشَر: لا تُعيد
    التشغيل ولا تُمدِّده. ولو دخلت المدّةُ المفتاحَ لصار كلُّ تعديلٍ للمدّة إطلاقاً جديداً.
    """
    act, db, trace = wired
    monkeypatch.setattr(act, "ACTUATOR_DEDUP_WINDOW_SEC", 60.0)
    db.rules[0]["action_payload"] = {"duration_sec": 60}
    asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))
    db.rules[0]["action_payload"] = {"duration_sec": 1200}
    asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))

    assert [(d, c) for d, c, _ in trace.mqtt] == [("valve-a", "open")]


def test_a_republished_dispatch_open_is_a_duplicate_on_the_wire(act):
    """إعادةُ نشر طلب التنفيذ نفسه (استرداد) تحمل الـ``ts`` نفسَه — ولو تغيّرت المدّة.

    والبرنامجُ الثابت يُسقِط المكرّرَ بـ``ts`` **قبل** فرع OPEN، فلا يصل التكرارُ إلى
    ``valveRequestedMs``: لا إعادة تشغيل ولا تمديد. والمدّة داخل التوقيع، فلا تُمدَّد
    رسالةٌ منشورة بتعديلها على السلك.
    """
    item = {"requested_at": "2026-11-09T10:00:00+00:00", "command_payload": {}}
    first = act._dispatch_wire_identity(item, {"idempotency_key": "k-1"}, "req-1")
    again = act._dispatch_wire_identity(item, {"idempotency_key": "k-1"}, "req-1")
    assert first == again and first[1]

    ts = first[1]
    original = json.loads(
        act._build_wire_message("OPEN", {"duration_sec": 60}, ts=ts, secret="s" * 32)
    )
    longer = json.loads(
        act._build_wire_message("OPEN", {"duration_sec": 1200}, ts=ts, secret="s" * 32)
    )
    assert original["ts"] == longer["ts"] == ts
    assert original["sig"] != longer["sig"], "المدّة خارج التوقيع ⇒ تُمدَّد بلا كسره"

    # R-C2: the v2 firmware drops a replay by its persisted counter (``ctr <= last_ctr``) in
    # ``verify_command`` — before ``valveRequestedMs`` — and the republish keeps its ``ctr``
    # (test_cmd_signing_v2.py::test_a_republished_dispatch_command_keeps_its_counter).
    fw = (ROOT / "firmware/esp32_mesh_gateway/esp32_mesh_gateway.ino").read_text("utf-8")
    callback = fw[fw.index("void mqttCallback(") :]
    assert callback.index("cmdauth::verify_command(") < callback.index("valveRequestedMs =")
    assert callback.index("persistLastCtr(m.ctr)") < callback.index("valveRequestedMs =")


@pytest.mark.parametrize("raises", [False, True])
def test_queue_gate_rule_and_compensation(wired, monkeypatch, raises):
    act, db, trace = wired
    monkeypatch.setattr(act, "ACTUATOR_MODE", "real")
    db.rules[0]["action_payload"] = {"duration_sec": 60}

    async def unavailable(**kwargs):
        if raises:
            raise TimeoutError("queue unavailable")
        return False

    monkeypatch.setattr(act, "record_command_queued", unavailable)
    result = asyncio.run(act.evaluate_rules("soil_moisture", 42.0, TENANT, "field-9"))
    assert trace.mqtt == []
    assert result[0]["sent"] is False and result[0]["reason"] == "command_queue_unavailable"
    prior = [
        {"device": "valve-a", "command": cmd, "payload": {"duration_sec": 60}}
        for cmd in ("open", "close")
    ]
    asyncio.run(act._compensate(prior, TENANT, "valve-b", "start", field_id="field-9"))
    assert [command for _, command, _ in trace.mqtt] == ["close"]
