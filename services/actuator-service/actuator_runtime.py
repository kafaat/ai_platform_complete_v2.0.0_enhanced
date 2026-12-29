#!/usr/bin/env python3
"""
SAHOOL v9.1 — Actuator Service (IoT Actuation Layer)
Scene Linkage: automation_rules → MQTT commands → device actuation
Supports: valves, pumps, fans, lights, motors via FastBee MQTT Broker
"""

from __future__ import annotations

import asyncio
import hashlib
import hmac
import json
import logging
import math
import os
import re
import sys
import time
from collections import Counter
from collections.abc import Awaitable, Callable, Collection
from contextlib import AsyncExitStack, asynccontextmanager
from datetime import UTC, date, datetime, timedelta, tzinfo
from functools import partial
from pathlib import Path
from typing import NamedTuple
from urllib.parse import quote, urlencode
from uuid import UUID, uuid4

import asyncpg
import httpx
from aiomqtt import Client as MQTTClient
from fastapi import FastAPI, Header, HTTPException
from pydantic import BaseModel, Field

from shared import automatic_irrigation_run as automatic_run
from shared.actuation_duration import MAX_OPEN_DURATION_SEC, open_duration_refusal
from shared.actuation_killswitch import (
    FAIL_CLOSED_REASON,
    is_actuation_halted,
    is_safe_direction,
)
from shared.actuation_killswitch import (
    sql_canonical_command as _sql_canonical_command,
)
from shared.actuator_idempotency import (
    decide_fire,
    idempotency_counters,
    resolve_idempotency_mode,
)
from shared.actuator_mode import resolve_actuator_mode
from shared.farm_clock import farm_zone
from shared.security.access_tokens import decode_access_token
from shared.security.gateway_deps import MIN_ASSERTION_KEY_LENGTH
from shared.security.service_tenant_assertion import create_tenant_assertion
from shared.security.token_revocation import (
    RevocationUnavailable,
    build_revocation_client,
    revocation_reason,
)
from shared.startup_retry import retry_startup_connect

# The pure delivery state machine lives next to this file; make the service directory
# importable whichever way this module is loaded (uvicorn, spec_from_file_location, tests).
if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import cmd_signing_v2 as cs  # noqa: E402
import command_delivery as cd  # noqa: E402
from device_telemetry import MeshReplayWindow, parse_mesh_sample  # noqa: E402
from mqtt_transport import mqtt_endpoint, mqtt_tls_kwargs  # noqa: E402

try:
    from shared.logging_config import setup_logging

    logger = setup_logging("actuator-service")
except ImportError:
    logging.basicConfig(
        level=logging.INFO, format='{"time":"%(asctime)s","svc":"actuator","msg":"%(message)s"}'
    )
    logger = logging.getLogger("actuator-service")

# ── Config ────────────────────────────────────────────────────
MQTT_BROKER_URL = os.getenv("MQTT_BROKER_URL", "mqtt://sahool-fastbee:1883")
# مصادقة MQTT: الوسيط المشدَّد (allow_anonymous false) يتطلّب اسم/كلمة مرور. تُمرَّر
# فقط إن ضُبط MQTT_USERNAME — يبقى الاتّصال المجهول متوافقًا للخلف لبيئات التطوير/
# الاختبار التي تشغّل وسيطًا مفتوحًا. لا سرّ في المستودع (يُقرأ من env حصرًا).
MQTT_USERNAME = os.getenv("MQTT_USERNAME", "").strip()
MQTT_PASSWORD = os.getenv("MQTT_PASSWORD", "")
MQTT_TLS_CA_FILE = os.getenv("MQTT_TLS_CA_FILE", "").strip()
# Explicit migration only: requires the dedicated TLS broker with device-bound ACLs.
FEATURE_DEVICE_MESH_TELEMETRY = os.getenv("FEATURE_DEVICE_MESH_TELEMETRY", "")
_mesh_replay = MeshReplayWindow()
# A refused mesh sample is logged once per (tenant, device, reason) per interval, so
# a misconfigured or noisy device is diagnosable without flooding the log.
# A module alias so tests can drive the throttle clock without patching time.monotonic,
# which the asyncio event loop also reads.
_monotonic = time.monotonic
_MESH_REJECT_LOG_INTERVAL_S = 60.0
_MESH_REJECT_LOG_MAX_KEYS = 1024
_mesh_reject_logged: dict[tuple[str, str, str], float] = {}
# When the table is full of unexpired keys, new keys are not logged one by one: a single
# summary per interval counts them, so the table never resets live throttles.
_mesh_reject_overflow = {"last": None, "suppressed": 0}


def _mqtt_auth_kwargs() -> dict:
    """kwargs مصادقة aiomqtt: {username, password} إن ضُبط MQTT_USERNAME، وإلّا {} (مجهول)."""
    if MQTT_USERNAME:
        return {"username": MQTT_USERNAME, "password": MQTT_PASSWORD}
    return {}


def _mqtt_transport_kwargs() -> dict:
    return mqtt_tls_kwargs(MQTT_BROKER_URL, MQTT_TLS_CA_FILE)


def _device_mesh_enabled() -> bool:
    return (
        FEATURE_DEVICE_MESH_TELEMETRY.strip().lower() in {"1", "true", "yes", "on"}
        and MQTT_BROKER_URL.startswith("mqtts://")
        and MQTT_USERNAME == "sahool-actuator-service"
        and bool(MQTT_PASSWORD)
        and bool(MQTT_TLS_CA_FILE)
    )


# وضع المُشغِّل (الإغلاق المرن، PR #394): real | simulation | disabled.
# إن لم يُضبط ACTUATOR_MODE (أو كان مجهولاً) ⇒ simulation (shared/actuator_mode.py)؛
# MQTT_BROKER_URL لا يُرجّح real — real يتطلّب تعييناً صريحاً. simulation لا ينشر
# لكن يُبقي السلسلة (command → ledger → simulated_ack) حيّةً دون وسيط FastBee.
ACTUATOR_MODE = resolve_actuator_mode(os.getenv("ACTUATOR_MODE"), MQTT_BROKER_URL)
# أعلام السلامة per-path (آمن افتراضيّاً fail-closed): لا مسار تنفيذ فيزيائيّ يعمل بلا
# تفعيل صريح. (أُعيدت بعد أن أسقطها تفكيك الراوترات — كانت في #481 Safety Hardening.)
#   • POST /command (تحكّم يدويّ)      ⇒ FEATURE_MANUAL_ACTUATOR_COMMANDS
#   • أتمتة القواعد (مسار المستشعرات)  ⇒ FEATURE_AUTOMATION_RULES_ACTUATION
#   • جسر القرار (dispatch)            ⇒ FEATURE_DISPATCH_ACTUATOR
FEATURE_MANUAL_ACTUATOR_COMMANDS = os.getenv("FEATURE_MANUAL_ACTUATOR_COMMANDS")
FEATURE_AUTOMATION_RULES_ACTUATION = os.getenv("FEATURE_AUTOMATION_RULES_ACTUATION")
FEATURE_DISPATCH_ACTUATOR = os.getenv("FEATURE_DISPATCH_ACTUATOR")
# ADR-0048, addendum 4: the service itself sends CLOSE at the end of every opening and says when
# no device acknowledged one. Off by default. The tenants whose openings are also ended after a
# restart are listed here or in ACTUATOR_DISPATCH_TENANT_IDS (RLS: the rows of a tenant can be read
# only by naming it); a tenant whose OPEN this process sent is served without being listed.
FEATURE_ACTUATOR_END_CLOSE = os.getenv("FEATURE_ACTUATOR_END_CLOSE")
ACTUATOR_END_CLOSE_TENANT_IDS = os.getenv("ACTUATOR_END_CLOSE_TENANT_IDS", "")
_DISPATCH_TRUTHY = {"1", "true", "yes", "on"}


def _dispatch_consumer_enabled(env_value: str | None) -> bool:
    """دالّة نقيّة: علم جسر القرار (dispatch)، default-OFF fail-closed."""
    return (env_value or "").strip().lower() in _DISPATCH_TRUTHY


def _water_assertion_key() -> str | None:
    key = os.getenv("ACTUATOR_WATER_ASSERTION_KEY", "")
    return key if len(key) >= MIN_ASSERTION_KEY_LENGTH and key.strip() else None


def _automation_actuation_enabled(env_value: str | None) -> bool:
    """دالّة نقيّة: علم أتمتة القواعد (مسار المستشعرات)، default-OFF fail-closed."""
    return (env_value or "").strip().lower() in _DISPATCH_TRUTHY


def _manual_commands_enabled(env_value: str | None) -> bool:
    """دالّة نقيّة: علم التحكّم اليدويّ POST /command، default-OFF fail-closed."""
    return (env_value or "").strip().lower() in _DISPATCH_TRUTHY


def _end_close_enabled(env_value: str | None) -> bool:
    """Pure: the end-of-opening CLOSE (ADR-0048, addendum 4), off by default."""
    return (env_value or "").strip().lower() in _DISPATCH_TRUTHY


def _safety_status(mode: str, dispatch_on: bool, automation_on: bool, manual_on: bool) -> dict:
    """دالّة نقيّة: تكوين سلامة طبقة التنفيذ الفيزيائيّ — **لا أسرار** (لا broker/tokens/
    tenant/secrets)، حالة فقط. physical_execution_enabled = (الوضع real)."""
    real = mode == "real"
    status = {
        "actuator_mode": mode,
        "physical_execution_enabled": real,
        "dispatch_bridge_enabled": bool(dispatch_on),
        "automation_rules_enabled": bool(automation_on),
        "manual_command_enabled": bool(manual_on),
    }
    if real:
        status["warning"] = "⚠️ PHYSICAL ACTUATION ENABLED — REAL MQTT COMMANDS MAY BE SENT ⚠️"
    return status


def _parse_risk_allowlist(env_value: str | None) -> set[str]:
    """دالّة نقيّة: قائمة المخاطر المسموح بأتمتتها (CSV) ⇒ مجموعة محارف صغيرة. فارغ ⇒ low,medium."""
    if not env_value or not env_value.strip():
        return {"low", "medium"}
    return {p.strip().lower() for p in env_value.split(",") if p.strip()}


def _is_risk_allowed(risk_level, allowlist: set[str]) -> bool:
    """دالّة نقيّة: هل يُسمح بأتمتة هذا المستوى؟ HIGH/CRITICAL خارج الافتراضيّ ⇒ لا (تبقى للإنسان)."""
    return str(risk_level or "").strip().lower() in allowlist


def _parse_dispatch_command(command):
    """دالّة نقيّة fail-safe: يفكّ حمولة أمر القرار ⇒ ``(device_id, cmd, payload)`` أو ``None``.

    أمر فاسد/ناقص ⇒ ``None`` (لا رمي) ⇒ يُعامَل القرار كـfailed (لا تخمين، لا إطلاق أعمى).
    يتسامح مع المفاتيح: ``device_id``/``device`` و``command``/``cmd``.
    """
    if isinstance(command, str):
        try:
            command = json.loads(command)
        except (ValueError, TypeError):
            return None
    if not isinstance(command, dict):
        return None
    device_id = command.get("device_id") or command.get("device")
    cmd = command.get("command") or command.get("cmd")
    if not isinstance(device_id, str) or not device_id:
        return None
    if not isinstance(cmd, str) or not cmd:
        return None
    payload = command.get("payload")
    if not isinstance(payload, dict):
        payload = {}
    return device_id, _canonical_command(cmd), payload


# TRANSPORT-ACK-MISLABELED-AS-EXECUTED-01: أُزيلت `_dispatch_outcome_status` — كانت تُترجم
# إقرارَ الوسيط إلى `executed` بلا مستدعٍ إنتاجيّ. الإيصالُ الحيّ يكتب `accepted`/`failed`
# و`published` (نقلٌ لا أثر)، و`executed` محجوزةٌ لِما يُثبِته تحقّقٌ من الأثر.


# ─── جسر القرار (ACTUATOR-DISPATCH-CONSUMER) — مستهلك طلبات التنفيذ المحكومة ───
# يغلق فجوة P0 من تدقيق المستهلكين 2026-07-12: كانت المساعدات النقيّة موجودة بلا
# حلقة تشغيليّة. الحلقة تستهلك feed decision-service للطلبات المصفوفة (equipment)،
# تطالب كلّ طلب ذرّيّاً (delivery_token)، تتحقّق (kill-switch fail-closed + قائمة
# المخاطر + صحّة الأمر)، ترسل MQTT عبر send_mqtt_command (يحترم ACTUATOR_MODE
# disabled/simulation/real)، ثمّ تسجّل إيصال accepted/failed — لا نتيجة بلا إيصال.
DECISION_SERVICE_URL = os.getenv("DECISION_SERVICE_URL", "http://sahool-decision-service:8160")
DECISION_SERVICE_TOKEN = os.getenv("DECISION_SERVICE_TOKEN", "")
# المستأجرون الذين يخدمهم هذا المُشغّل — تعيين صريح من المشغّل (لا تخمين مستأجرين).
ACTUATOR_DISPATCH_TENANT_IDS = os.getenv("ACTUATOR_DISPATCH_TENANT_IDS", "")
ACTUATOR_DISPATCH_POLL_SECONDS = float(os.getenv("ACTUATOR_DISPATCH_POLL_SECONDS", "10"))
ACTUATOR_DISPATCH_RISK_ALLOWLIST = os.getenv("ACTUATOR_DISPATCH_RISK_ALLOWLIST")
_DISPATCH_ADAPTER_ID = os.getenv("ACTUATOR_DISPATCH_ADAPTER_ID", "actuator-service")
# device_commands_log.triggered_by for commands the decision dispatch consumer publishes.
_DISPATCH_TRIGGERED_BY = "decision_dispatch"
ACTUATOR_DELIVERY_TOKEN_KEY = os.getenv("ACTUATOR_DELIVERY_TOKEN_KEY", "")
ACTUATOR_DEVICE_STALE_SECONDS = float(os.getenv("ACTUATOR_DEVICE_STALE_SECONDS", "900"))


def _delivery_token(tenant_id: str, execution_request_id: str) -> str:
    """Deterministic secret-bound token so an in-flight claim can be recovered after restart."""
    key = ACTUATOR_DELIVERY_TOKEN_KEY.strip()
    if not key:
        # Development/simulation compatibility only. Production readiness rejects this below.
        key = DECISION_SERVICE_TOKEN.strip()
    if not key:
        return ""
    msg = f"{tenant_id}|{execution_request_id}|{_DISPATCH_ADAPTER_ID}".encode()
    return hmac.new(key.encode(), msg, hashlib.sha256).hexdigest()


def _receipt_id(execution_request_id: str) -> str:
    return (
        "rcpt_"
        + hashlib.sha256(f"{_DISPATCH_ADAPTER_ID}|{execution_request_id}".encode()).hexdigest()[:20]
    )


def _plan_dispatch_execution(item: dict, *, allowlist: set[str]):
    """دالّة نقيّة: خطّة معالجة طلب تنفيذ واحد — قابلة للاختبار بلا شبكة/قاعدة.

    تُرجِع أحد: ``("invalid_command",)`` أمر فاسد ⇒ إيصال failed؛
    ``("target_mismatch", expected, actual)`` الهدف السلطوي لا يطابق جهاز الحمولة؛
    ``("refused_risk", level)`` مخاطرة مُعلَنة خارج المسموح ⇒ إيصال failed؛
    ``("send", device_id, cmd, payload)`` جاهز للإرسال.
    """
    parsed = _parse_dispatch_command(item.get("command_payload"))
    if parsed is None:
        return ("invalid_command",)
    device_id, cmd, payload = parsed
    target_id = str(item.get("target_id") or "").strip()
    if target_id and target_id != device_id:
        return ("target_mismatch", target_id, device_id)
    raw = item.get("command_payload")
    if isinstance(raw, str):
        raw = json.loads(raw)  # Already validated by _parse_dispatch_command.
    outer_field = str(raw.get("field_id") or "").strip()
    inner_field = str(payload.get("field_id") or "").strip()
    if outer_field and inner_field and outer_field != inner_field:
        return ("command_field_mismatch",)
    if outer_field:
        payload = {**payload, "field_id": outer_field}
    # F2: the risk allowlist keeps high-risk automation for a human; a CLOSE stops water and is
    # never held for its declared risk.
    closing = is_safe_direction(cmd) and _to_firmware_wire(cmd, payload)[0] == "CLOSE"
    for declared_risk in (raw.get("risk_level"), payload.get("risk_level")):
        if (
            not closing
            and declared_risk is not None
            and not _is_risk_allowed(declared_risk, allowlist)
        ):
            return ("refused_risk", str(declared_risk))
    # A4: أمرٌ لا يفهمه البرنامج الثابت يُرفَض بسببه في الإيصال، لا «accepted» بلا حركة.
    wire_cmd, wire_reason = _to_firmware_wire(cmd, payload)
    if wire_cmd is None:
        return ("unsupported_command", wire_reason)
    return ("send", device_id, cmd, payload)


def _bind_execution_plan(payload: dict, item: dict) -> dict:
    """Pure: the recorded payload carries the claimed request's ``execution_plan_id``.

    A value the requester put in the command is replaced; with none on the request it is
    dropped rather than trusted.
    """
    bound = {k: v for k, v in payload.items() if k != "execution_plan_id"}
    plan_id = str(item.get("execution_plan_id") or "").strip()
    if plan_id:
        bound["execution_plan_id"] = plan_id
    return bound


def _dispatch_wire_identity(item: dict, payload: dict, req_id: str) -> tuple[str, str | None]:
    """دالّة نقيّة (A5): هويّة أمر الإرسال **الثابتة** عبر إعادة النشر (استرداد بعد إعادة تشغيل).

    ``command_id`` = مفتاح idempotency الأمر (أو معرّف الطلب)، و``issued_at`` = ``requested_at``
    للطلب — لا ``now()``. فيحمل النشرُ المُعاد نفسَ ``ts`` ويكتشفه البرنامج الثابت مكرّراً.

    A CLOSE is identified by its own request, never by a key the requester chose: a key already
    used by an OPEN refused it (``command_id_conflict``), and one used by an earlier CLOSE read as
    a replay, so nothing was sent. The request id is as stable across a recovery as the key.
    """
    raw = item.get("command_payload")
    key = payload.get("idempotency_key")
    if not key and isinstance(raw, dict):
        key = raw.get("idempotency_key")
    parsed = _parse_dispatch_command(raw)
    if parsed is not None and is_safe_direction(parsed[1]):
        key = None
    command_id = str(key or req_id)
    requested_at = item.get("requested_at")
    # البرنامج الثابت يكشف التكرار بـts وحده (حلقة 16 في الذاكرة). و``requested_at`` وحده
    # يتشاركه أمران أُدرجا في معاملةٍ واحدة (now() = بداية المعاملة)، فيُسقَط الثاني — مثلاً
    # CLOSE — مكرّراً بصمت. لاحقةٌ قصيرة مشتقّة من هويّة الأمر تجعله فريداً لكلّ أمر وثابتاً
    # عبر إعادة النشر. والطول محسوب: رسالة HMAC في البرنامج الثابت ``char msg[96]``.
    issued_at = None
    if requested_at:
        tag = hashlib.sha256(command_id.encode("utf-8")).hexdigest()[:12]
        issued_at = f"{requested_at}~{tag}"
    return command_id, issued_at


def _device_dispatch_gate(
    record: dict | None,
    *,
    tenant_id: str,
    field_id: str | None,
    now: datetime,
    stale_seconds: float,
) -> tuple[bool, str]:
    """Pure fail-closed device gate for governed physical dispatch."""
    if not record:
        return False, "device_not_found"
    if str(record.get("tenant_id") or "") != str(tenant_id):
        return False, "device_tenant_mismatch"
    if str(record.get("type") or "").lower() != "actuator":
        return False, "device_not_actuator"
    if field_id and str(record.get("field_id") or "").strip() != str(field_id).strip():
        return False, "device_field_mismatch"
    if str(record.get("status") or "").lower() != "online":
        return False, "device_not_online"
    last_seen = record.get("last_seen_at")
    if last_seen is None:
        return False, "device_last_seen_missing"
    if getattr(last_seen, "tzinfo", None) is None:
        last_seen = last_seen.replace(tzinfo=UTC)
    age = (now - last_seen).total_seconds()
    if age < 0 or age > max(0.0, stale_seconds):
        return False, "device_telemetry_stale"
    return True, "ok"


def _device_dispatch_verdict(
    record: dict | None,
    *,
    tenant_id: str,
    field_id: str | None,
    now: datetime,
    stale_seconds: float,
) -> tuple[bool, str, str | None]:
    """Pure: the device gate plus the device's registered field (stripped; blank → None)."""
    ok, reason = _device_dispatch_gate(
        record, tenant_id=tenant_id, field_id=field_id, now=now, stale_seconds=stale_seconds
    )
    device_field = (str(record.get("field_id") or "").strip() or None) if record else None
    return ok, reason, device_field


# ── F2 (ADR-0048 §5): a CLOSE to a known device is never refused because the registry is down ──
# Every successful registry read remembers the device's owner, type and field. When a later read
# fails, a CLOSE (and only a CLOSE) may use what was last read, with the fallback recorded. An
# OPEN never does: it still needs a fresh read. A device has one owner (``device_id`` is the
# registry's primary key), so it has one entry. It changes hands when the registry shows the row to
# another tenant, and goes when the registry shows no row to the tenant it belongs to. A tenant that
# only names someone else's device is shown no row either, and that is no answer about the owner.
_DEVICE_CACHE_MAX = 4096
_device_cache: dict[str, dict] = {}

#: Hard bound on one database step: borrowing the connection, its statements, the commit and the
#: return to the pool. A CLOSE waits for at most two steps before it is published (the registry
#: read and the queue insert), three on the rules path when the cluster dedup store is used.
_DB_STEP_TIMEOUT_SEC = 5.0


def _cut_connection(conn, task: asyncio.Task | None = None) -> None:
    try:
        conn.terminate()
    except asyncpg.InterfaceError:  # returned to the pool in this very loop iteration
        return
    if task is not None and task.cancelling():
        # The task was cancelled in a statement, and asyncpg waits for the server to confirm the
        # cancellation. The connection that would have carried it is gone: wait no longer.
        task.cancel()


@asynccontextmanager
async def _db():
    """One pooled connection for one bounded database step (``_DB_STEP_TIMEOUT_SEC``).

    ``asyncio.timeout`` around asyncpg does not bound a step when the server goes silent: it
    cancels the statement once, and asyncpg then waits, without a limit, for the server to
    confirm the cancellation. So the deadline cuts the connection instead. Whatever statement,
    commit or release was waiting on it fails at once, and the pool opens a new connection for
    the next loan. A step cut during its commit may or may not have been committed. A caller that
    gives up earlier cuts the connection too, wherever the step is.
    """
    loop = asyncio.get_running_loop()
    deadline = loop.time() + _DB_STEP_TIMEOUT_SEC
    cut: asyncio.TimerHandle | None = None
    conn = None
    try:
        async with AsyncExitStack() as loan:
            async with asyncio.timeout_at(deadline):
                conn = await loan.enter_async_context(_pool.acquire())
            cut = loop.call_at(deadline, _cut_connection, conn, asyncio.current_task())
            try:
                yield conn
            except asyncio.CancelledError:
                # Not returned to the pool: the return would wait, in a task of its own and
                # without a limit, for the server to confirm the cancelled statement.
                _cut_connection(conn)
                raise
    except asyncio.CancelledError:
        # The caller may have given up during the return itself, which asyncpg shields: it goes on
        # in a task of its own, and ``cut`` ends below. On a silent line it would wait for ever
        # and keep its place in the pool.
        if conn is not None:
            _cut_connection(conn)
        raise
    finally:
        if cut is not None:
            cut.cancel()


def _to_give_up(memory: dict, tenant_of: Callable, newcomer: str):
    """The key to drop from a full memory: the oldest of the tenant that holds the most.

    So many entries of one tenant do not push out another tenant's few. On a tie ``newcomer``,
    the tenant the room is for, gives up its own.
    """
    held = Counter(tenant_of(key) for key in memory)  # LEGACY_OK: a loop over the argument
    most = max(held, key=lambda tenant: (held[tenant], tenant == newcomer))
    return next(key for key in memory if tenant_of(key) == most)  # LEGACY_OK: same loop


def _remember_device(tenant_id: str, device_id: str, record: dict | None) -> None:
    """Take over what the registry just answered to ``tenant_id`` about ``device_id``.

    Only an owned device takes room, and when there is none left ``_to_give_up`` makes it.
    """
    if not record or str(record.get("tenant_id") or "") != str(tenant_id):
        if _cached_close_target(device_id, tenant_id) is not None:
            del _device_cache[device_id]
        return
    _device_cache.pop(device_id, None)  # re-inserted last: the first entry is the oldest read
    if len(_device_cache) >= _DEVICE_CACHE_MAX:
        del _device_cache[
            _to_give_up(_device_cache, lambda d: _device_cache[d]["tenant_id"], str(tenant_id))
        ]
    _device_cache[device_id] = {
        "tenant_id": str(record.get("tenant_id") or ""),
        "type": str(record.get("type") or ""),
        "field_id": (str(record.get("field_id") or "").strip() or None),
    }


def _cached_close_target(device_id: str, tenant_id: str) -> dict | None:
    """The last known registry record of a device this tenant owns, or ``None`` (pure read)."""
    record = _device_cache.get(device_id)
    if record is None or record["tenant_id"] != str(tenant_id):
        return None
    return record


#: The registry gave no answer. For a CLOSE to a device not read before, that is not a refusal.
_REGISTRY_UNREADABLE = frozenset({"device_registry_unavailable", "device_registry_error"})
#: The registry answered that the tenant has no such device.
_NOT_THIS_TENANTS = frozenset({"device_not_found", "device_tenant_mismatch"})


def _close_bypass_reason(reason: str) -> bool:
    """A device-gate refusal a CLOSE does not stop for: liveness, not identity or tenancy."""
    return reason in {"device_not_online", "device_last_seen_missing", "device_telemetry_stale"}


async def _validate_dispatch_device(
    tenant_id: str, device_id: str, field_id: str | None, command: str | None = None
) -> tuple[bool, str, str | None]:
    """Read the canonical device registry under tenant RLS and apply the pure safety gate.

    Also returns the device's registered field: the field kill switch must hold a command
    that names no field by the field its valve is installed in.

    A CLOSE (safe direction) is not refused for liveness (offline, stale or missing telemetry)
    nor because the registry cannot be read, when the last successful read showed this tenant's
    actuator; the verdict then names the fallback (``ok_close:<reason>``).
    """
    closing = is_safe_direction(command)

    def _close_fallback(reason: str) -> tuple[bool, str, str | None] | None:
        if not closing:
            return None
        cached = _cached_close_target(device_id, tenant_id)
        if cached is None or cached["type"].lower() != "actuator":
            return None
        if field_id and cached["field_id"] != str(field_id).strip():
            return None
        return True, f"ok_close:{reason}", cached["field_id"]

    if _pool is None:
        return _close_fallback("device_registry_unavailable") or (
            False,
            "device_registry_unavailable",
            None,
        )
    try:
        async with _db() as conn:
            async with conn.transaction():
                await conn.execute(
                    "SELECT set_config('app.current_tenant', $1, true)", str(tenant_id)
                )
                row = await conn.fetchrow(
                    """SELECT device_id, tenant_id::text AS tenant_id, type, field_id, status, last_seen_at
                       FROM iot_devices WHERE device_id=$1""",
                    device_id,
                )
        record = dict(row) if row else None
        _remember_device(tenant_id, device_id, record)
        ok, reason, device_field = _device_dispatch_verdict(
            record,
            tenant_id=tenant_id,
            field_id=field_id,
            now=datetime.now(UTC),
            stale_seconds=ACTUATOR_DEVICE_STALE_SECONDS,
        )
        if not ok and closing and _close_bypass_reason(reason):
            return True, f"ok_close:{reason}", device_field
        return ok, reason, device_field
    except Exception as exc:  # noqa: BLE001
        logger.error("dispatch device validation failed for %s: %s", device_id, exc)
        return _close_fallback("device_registry_error") or (False, "device_registry_error", None)


def _dispatch_tenants(env_value: str | None) -> list[str]:
    """دالّة نقيّة: قائمة المستأجرين من CSV — فارغة تعني «لا تشغيل» لا «كلّ المستأجرين»."""
    tenants: dict[str, None] = {}
    for configured in (env_value or "").split(","):
        tenant = configured.strip()
        if not tenant:
            continue
        try:
            # PostgreSQL and the owners return canonical UUID text. Use the same identity
            # for the registry, owner assertions and the claim token on every cycle.
            tenant = str(UUID(tenant))
        except ValueError:
            # Preserve exact development tenant labels without treating them as UUID aliases.
            pass
        tenants[tenant] = None
    return list(tenants)


async def _decision_request(client, method: str, path: str, tenant_id: str, json_body=None):
    headers = {"X-Tenant-Id": tenant_id}
    if DECISION_SERVICE_TOKEN:
        headers["Authorization"] = f"Bearer {DECISION_SERVICE_TOKEN}"
    url = f"{DECISION_SERVICE_URL.rstrip('/')}{path}"
    resp = await client.request(method, url, headers=headers, json=json_body, timeout=15.0)
    return resp


_WATER_UNAVAILABLE = "water_preopen_unavailable"
_WATER_OWNER_TIMEOUT_SEC = 2.0
_WATER_REFUSAL_REASONS = (
    "automatic_well_reservation_required",
    "automatic_well_reservation_settled",
    "automatic_well_reservation_not_live",
    "automatic_well_reservation_not_for_this_opening",
    "automatic_well_reservation_source_changed",
    "automatic_well_reservation_outside_window",
    "water_source_binding_unresolved",
    "water_source_assignment_changes_in_horizon",
    "water_salinity_gate_blocked",
    "soil_salinity_review_required",
    "water_quality_evidence_required",
    "water_quality_sample_required",
    "automatic_run_evidence_changed",
    "automatic_run_not_in_force",
    # The proposal's ledger row is not the one it was read from any more.
    "water_ledger_decision_not_current",
)


async def _water_preopen_blocker(
    client: httpx.AsyncClient,
    *,
    tenant_id: str,
    field_id: str,
    device_id: str,
    duration_ms: int,
    execution_request_id: str,
    dispatch_authorization_id: str | None = None,
    execution_plan_id: str | None = None,
    run_opening: int | None = None,
) -> str | None:
    """Fail closed unless the platform decision matches this exact opening."""
    key = _water_assertion_key()
    key_id = os.getenv("ACTUATOR_WATER_ASSERTION_KEY_ID", "current")
    base = os.getenv("ACTUATOR_WATER_PLATFORM_URL", "http://sahool-platform:8000").rstrip("/")
    if key is None or not base or not field_id or not device_id or duration_ms <= 0:
        return _WATER_UNAVAILABLE
    field = quote(field_id, safe="")
    binding = {
        "tenant_id": tenant_id,
        "device_id": device_id,
        "duration_ms": duration_ms,
        "execution_request_id": execution_request_id,
    }
    if dispatch_authorization_id is not None:
        binding["dispatch_authorization_id"] = dispatch_authorization_id
    # The platform compares a sealed run's evidence with its records before each opening (ADR-0060).
    if execution_plan_id is not None:
        binding["execution_plan_id"] = execution_plan_id
    if run_opening is not None:
        binding["run_opening"] = run_opening
    query = urlencode({"water_preopen": "1", **binding})
    path = f"/internal/fields/{field}/state?{query}"
    request_id = str(uuid4())
    try:
        assertion = create_tenant_assertion(
            key,
            "actuator-service",
            tenant_id,
            key_id=key_id,
            method="GET",
            path=path,
            request_id=request_id,
        )
        async with asyncio.timeout(_WATER_OWNER_TIMEOUT_SEC):
            response = await client.get(
                f"{base}{path}",
                headers={
                    "X-Service-Name": "actuator-service",
                    "X-Request-Id": request_id,
                    "X-Tenant-Assertion": assertion,
                },
                follow_redirects=False,
            )
            if response.status_code != 200:
                return _WATER_UNAVAILABLE
            verdict = response.json()
    except (httpx.HTTPError, TimeoutError, ValueError):
        return _WATER_UNAVAILABLE
    if (
        not isinstance(verdict, dict)
        or verdict.get("field_id") != field_id
        or type(verdict.get("duration_ms")) is not int
        or verdict.get("dispatch_authorization_id") != dispatch_authorization_id
        or any(verdict.get(name) != expected for name, expected in binding.items())
    ):
        return _WATER_UNAVAILABLE
    if verdict.get("allowed") is True and verdict.get("reason") is None:
        return None
    reason = verdict.get("reason")
    if verdict.get("allowed") is False and reason in _WATER_REFUSAL_REASONS:
        return reason
    return _WATER_UNAVAILABLE


async def _dispatch_feeds(client, tenant_id: str) -> tuple[list[dict], dict] | None:
    recovery = await _decision_request(
        client,
        "GET",
        f"/v1/execution-requests/recovery?adapter_id={_DISPATCH_ADAPTER_ID}&target_type=equipment&limit={_DISPATCH_FEED_LIMIT}",
        tenant_id,
    )
    if recovery.status_code != 200:
        logger.debug(f"dispatch recovery {tenant_id}: HTTP {recovery.status_code} — skip cycle")
        return None
    feed = await _decision_request(
        client,
        "GET",
        f"/v1/execution-requests?state=queued&target_type=equipment&limit={_DISPATCH_FEED_LIMIT}",
        tenant_id,
    )
    if feed.status_code != 200:
        # mirror/SoR-off ⇒ 503 صادق من الخدمة — لا عمل يُستهلك، ولا يُخترع.
        logger.debug(f"dispatch feed {tenant_id}: HTTP {feed.status_code} — skip cycle")
        return None
    return (recovery.json() or {}).get("items") or [], feed.json() or {}


async def _dispatch_closes(
    client, tenant_id: str, items: list[dict], *, allowlist: set[str]
) -> int:
    # A transition from queued to recovery while reading the two feeds can repeat an id.
    items = list(
        {
            item["execution_request_id"]: item for item in items if item.get("execution_request_id")
        }.values()
    )
    # Note all stops before any network call, then send them independently.
    for item in items:
        device = _parse_dispatch_command(item["command_payload"])[0]
        _note_close(tenant_id, device, _requested_us(item))
    slots = asyncio.Semaphore(_DISPATCH_REQUEST_CONCURRENCY)
    results = await asyncio.gather(
        *(
            _dispatch_items(client, tenant_id, [item], allowlist=allowlist, slots=slots)
            for item in items
        ),
        return_exceptions=True,
    )
    processed = 0
    for outcome in results:
        if isinstance(outcome, BaseException):
            logger.error(f"dispatch consumer ({tenant_id}): {outcome!r}")
        else:
            processed += outcome[0]
    return processed


async def run_dispatch_consumer_once(client, tenant_id: str, *, allowlist: set[str]) -> int:
    """دورة استهلاك واحدة لمستأجر واحد: feed ⇒ (kill-switch) ⇒ claim ⇒ MQTT ⇒ receipt."""
    feeds = await _dispatch_feeds(client, tenant_id)
    if feeds is None:
        return 0
    recovery, queued = feeds
    queued_items = queued.get("items") or []
    # Recover receipts first; an existing queue row never authorizes a second opening.
    items = recovery + queued_items
    closes = [item for item in items if _is_dispatch_close(item)]
    others = [item for item in items if not _is_dispatch_close(item)]
    drop_held = False
    if len(queued_items) >= _DISPATCH_FEED_LIMIT and not queued.get("closes_first"):
        # A decision-service that does not put CLOSE commands first, and a full page: a CLOSE may
        # be waiting behind it. Requests held by the kill switch would keep the page full, so they
        # are refused with a receipt instead of staying queued.
        drop_held = not any(_is_dispatch_close(item) for item in queued_items)
        if drop_held:
            logger.error(
                "dispatch feed %s: a full page of openings and no CLOSE-first order; held ones "
                "are refused so that a CLOSE behind them can be seen",
                tenant_id,
            )
    seen_closes = {item.get("execution_request_id") for item in closes}

    async def poll_new_closes() -> int:
        # Only the feed re-read is bounded. An already claimed stop retains its ordinary delivery path.
        try:
            async with asyncio.timeout(_WATER_OWNER_TIMEOUT_SEC):
                fresh = await _dispatch_feeds(client, tenant_id)
        except (httpx.HTTPError, TimeoutError, ValueError) as exc:
            logger.warning("CLOSE feed recheck unavailable for %s: %r", tenant_id, exc)
            return 0
        if fresh is None:
            return 0
        inflight, waiting = fresh
        new_closes = [
            item
            for item in inflight + (waiting.get("items") or [])
            if _is_dispatch_close(item) and item.get("execution_request_id") not in seen_closes
        ]
        seen_closes.update(item.get("execution_request_id") for item in new_closes)
        return await _dispatch_closes(client, tenant_id, new_closes, allowlist=allowlist)

    processed = await _dispatch_closes(client, tenant_id, closes, allowlist=allowlist)
    count, paused_for_water = await _dispatch_items(
        client,
        tenant_id,
        others,
        allowlist=allowlist,
        until=asyncio.get_running_loop().time() + _DISPATCH_OPENS_BUDGET_SEC,
        drop_held={item.get("execution_request_id") for item in queued_items} if drop_held else (),
        poll_closes=poll_new_closes if ACTUATOR_MODE == "real" else None,
    )
    return processed + count + (await poll_new_closes() if paused_for_water else 0)


#: One page of the decision feed (its maximum).
_DISPATCH_FEED_LIMIT = 100
#: Claims and receipts sent at the same time for one tenant's CLOSE requests. It limits the calls
#: to decision-service only: no CLOSE waits for another one's database steps.
_DISPATCH_REQUEST_CONCURRENCY = 10
#: No further OPEN is started in a cycle after this long: the next cycle looks for a CLOSE first.
_DISPATCH_OPENS_BUDGET_SEC = 10.0
#: While a batch is opening valves, discover new stops between sends after spending this long.
#: Several quick OPENs share the same feed read. An outage triggers an immediate read instead.
_DISPATCH_CLOSE_RECHECK_SEC = 0.5
#: A broker-side claim replay must leave the opening pending if Decision is unavailable.
_DISPATCH_CLAIM_RECHECK_SEC = 2.0


def _is_dispatch_close(item: dict) -> bool:
    """Pure: does this request ask for a CLOSE (the kill switch's own list of commands)?"""
    parsed = _parse_dispatch_command(item.get("command_payload"))
    return parsed is not None and is_safe_direction(parsed[1])


def _requested_at(item: dict) -> datetime | None:
    try:
        moment = datetime.fromisoformat(str(item.get("requested_at")))
    except ValueError:
        return None
    return moment if moment.tzinfo else moment.replace(tzinfo=UTC)


def _requested_us(item: dict) -> int:
    """Pure: the request's time in microseconds since 1970; 0 (before every CLOSE) if unknown."""
    moment = _requested_at(item)
    return (moment - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(microseconds=1) if moment else 0


# ── An OPEN requested before a CLOSE is never sent after it (ADR-0048, addendum 3) ──
# A dispatched OPEN can wait: behind a full page, under the kill switch, through a restart. The
# CLOSE does not wait. So each dispatched OPEN is compared, when it is queued, with every CLOSE
# this service handled for that device: the rows of ``device_commands_log`` (any origin, any
# outcome: whether or not it was delivered, somebody asked for a closed valve after asking for
# this OPEN; one that was not sent because the same one had just been: ``_ask_again``), and the
# two memories below for a CLOSE that has no row yet.
#
# Clocks: two requests of decision-service compare by its own ``requested_at``. A CLOSE of any
# other origin has the time of its row (database clock) or of its arrival here (service clock).
_CLOSES_MAX = 4096
#: (tenant, device) -> the time of the latest CLOSE known to this process, in microseconds.
_closes: dict[tuple[str, str], int] = {}
#: A CLOSE this service must send once more, at every turn of ``repeat_loop`` until it is recorded
#: and sent or too old: one sent without a row (the database gave no answer; another replica, or
#: this one after a restart, does not know of it), and one of its own that the broker did not take.
_closes_to_repeat: dict[tuple[str, str], int] = {}
_CLOSE_REPEAT_MAX_SEC = 3600


def _note_close(
    tenant_id: str, device_id: str, requested_us: int | None, *, repeat: bool = False
) -> None:
    """Remember a CLOSE. One with no known request time counts from now."""
    key = (str(tenant_id).lower(), device_id)
    memory = _closes_to_repeat if repeat else _closes
    known = memory.pop(key, 0)  # re-inserted last: the first entry is the one longest untouched
    if len(memory) >= _CLOSES_MAX:
        lost = _to_give_up(memory, lambda entry: entry[0], key[0])
        del memory[lost]
        if repeat:
            logger.error("the CLOSE to %s was not sent again: too many to repeat", lost[1])
    memory[key] = max(known, requested_us or time.time_ns() // 1000)


async def _dispatch_items(
    client,
    tenant_id: str,
    items: list[dict],
    *,
    allowlist: set[str],
    slots: asyncio.Semaphore | None = None,
    until: float | None = None,
    drop_held: Collection[str] = (),
    poll_closes: Callable[[], Awaitable[int]] | None = None,
) -> tuple[int, bool]:
    """Handle ``items`` one by one: (kill-switch) ⇒ claim ⇒ MQTT ⇒ receipt.

    ``slots`` limits the claims and receipts sent at the same time by concurrent calls.
    ``until``: start no item after this event-loop time. ``drop_held``: request ids to refuse,
    instead of leaving queued, when the kill switch holds them.

    A CLOSE that could not be sent gets no receipt: a receipt is final, and without one the
    request stays on the recovery feed and is tried again in the next cycle. The second returned
    value asks the caller to recheck the CLOSE feed after an OPEN paused for unavailable evidence.
    """
    processed = 0
    slots = slots or asyncio.Semaphore(1)

    async def _post(path: str, body: dict):
        async with slots:
            return await _decision_request(client, "POST", path, tenant_id, json_body=body)

    clock = asyncio.get_running_loop().time
    last_close_poll = clock()
    for item in items:
        if poll_closes is not None and clock() - last_close_poll >= _DISPATCH_CLOSE_RECHECK_SEC:
            processed += await poll_closes()
            last_close_poll = clock()
        if until is not None and asyncio.get_running_loop().time() >= until:
            break
        req_id = item.get("execution_request_id")
        if not req_id:
            continue
        # kill-switch أوّلاً وقبل المطالبة: مُشتبَك ⇒ اترك الطلب مصفوفاً (لا استهلاك،
        # لا فشل) — يُنفَّذ بعد فكّ الإيقاف. تعذّر القاعدة ⇒ fail-closed (لا مطالبة).
        if _pool is None:
            logger.warning(
                "dispatch consumer: DATABASE_URL غائب — kill-switch غير قابل للفحص ⇒ لا مطالبة"
            )
            return processed, False
        # ACTUATOR-KILLSWITCH-BLOCKS-CLOSE-01: CLOSE/OFF is the safe direction and is never held
        # by the kill-switch (nor by its fail-closed answer). Other requests stay queued; the
        # loop continues so a CLOSE queued behind an OPEN is not starved by the halt.
        pre = _parse_dispatch_command(item.get("command_payload"))
        recovering_open = (
            ACTUATOR_MODE == "real"
            and pre is not None
            and not is_safe_direction(pre[1])
            and "claimed_at" in item
        )
        # `_consult_killswitch`: CLOSE لا يستعير اتّصالاً أصلاً، فتعذّرُ المجمّع لا يحجبه.
        # The emergency stop ends a sealed run (ADR-0060): an opening of it does not wait for the
        # switch to be released, and is refused by a stop engaged since it was asked for even if
        # nobody saw it on. A switch nobody can read is not an engaged one: that opening waits.
        of_run = pre is not None and pre[2].get("run_opening") is not None
        stop_since = _requested_at(item) if of_run else None
        halted, halt_reason = await _consult_killswitch(
            tenant_id, None, None, command=pre[1] if pre else None, since=stop_since
        )
        run_stopped = halted and halt_reason != FAIL_CLOSED_REASON and of_run
        if halted and req_id not in drop_held and not recovering_open and not run_stopped:
            logger.warning(
                f"dispatch consumer: kill-switch مُشتبَك ({halt_reason}) — الطلب {req_id} يبقى مصفوفاً"
            )
            continue
        delivery_token = _delivery_token(tenant_id, req_id)
        if not delivery_token:
            logger.error(
                "dispatch consumer: no ACTUATOR_DELIVERY_TOKEN_KEY/DECISION_SERVICE_TOKEN — fail closed"
            )
            return processed, False
        claim_request = partial(
            _post,
            f"/v1/execution-requests/{req_id}/claim",
            {
                "adapter_id": _DISPATCH_ADAPTER_ID,
                "adapter_kind": "equipment",
                "delivery_token": delivery_token,
            },
        )
        asked_at = clock()
        claim = await claim_request()
        if claim.status_code != 200:
            continue  # سبقنا adapter آخر (409) أو اختفى الطلب (404) — الادّعاء الذرّيّ حكم.
        window_end = claim_end = None
        claimed = {}
        if pre and not is_safe_direction(pre[1]):
            try:
                claimed = claim.json()
            except ValueError:
                return processed, True
            if not isinstance(claimed, dict):
                return processed, True
            claim_end = _original_claim_end(asked_at, claimed, recovering="claimed_at" in item)
            recovering_open = recovering_open or (
                ACTUATOR_MODE == "real" and claimed.get("replay") is True
            )
            # What was left of the plan's window when decision-service answered, on its own clock.
            # Counted from before the question, so it never ends later here than it does there.
            window_left = claimed.get("plan_window_remaining_s")
            if isinstance(window_left, int | float) and not isinstance(window_left, bool):
                window_end = asked_at + window_left
            # decision-service knows of a CLOSE this process does not. (An older one says nothing.)
            later_close = claimed.get("later_close_requested_at")
            if later_close:
                _note_close(tenant_id, pre[0], _requested_us({"requested_at": later_close}))
        plan = (
            (
                "killswitch_unreadable_and_queue_full"
                if halt_reason == FAIL_CLOSED_REASON
                else f"killswitch:{halt_reason}"
                if run_stopped
                else "killswitch_held_and_queue_full",
            )
            if halted and not recovering_open
            else _plan_dispatch_execution(item, allowlist=allowlist)
        )
        if halted and recovering_open and plan[0] != "send":
            continue
        nothing_sent = False
        if plan[0] == "send":
            _, device_id, cmd, payload = plan
            closing = is_safe_direction(cmd)
            requested_us = _requested_us(item)
            unsent_close = False
            queue = closed_again = None
            previously_published = False
            field_id = str(payload.get("field_id") or "").strip() or None
            governed_open = ACTUATOR_MODE == "real" and not closing
            if recovering_open and field_id:
                # The prior attempt has a stable owner field/plan binding. Read its outcome
                # before present-day checks can replace it with a new refusal.
                command_id, _ = _dispatch_wire_identity(item, payload, req_id)
                recovery_payload = _bind_execution_plan({**payload, "field_id": field_id}, item)
                try:
                    queue = await _prepare_publication(
                        tenant_id=tenant_id,
                        device_id=device_id,
                        command=cmd,
                        payload=recovery_payload,
                        command_id=command_id,
                        triggered_by=_DISPATCH_TRIGGERED_BY,
                        existing_only=True,
                    )
                except ConnectionError:
                    return processed, True
                if queue is not None and queue.reason == "existing_queued":
                    # No newer receipt can settle while the previous handoff is uncertain.
                    continue
            if queue is not None:
                previously_published = queue.reason in (
                    "existing_published",
                    "existing_device_acked",
                )
                sent = previously_published
                receipt_status = "accepted" if sent else "failed"
                device_reason = "previous_dispatch"
            elif run_stopped and field_id:
                # Claimed, and the look above found no row of it: it never left this service.
                sent, receipt_status = False, "failed"
                device_reason = f"killswitch:{halt_reason}"
            elif halted:
                continue
            else:
                device_ok, device_reason, device_field = await _validate_dispatch_device(
                    tenant_id, device_id, field_id, cmd
                )
                if device_ok and not (field_id or device_field) and not closing:
                    # Legacy requests may lack the field required by the scoped kill switch.
                    device_ok, device_reason = False, "dispatch_field_unbound"
                if device_ok:
                    # Re-check the scoped kill-switch after the command has been parsed: tenant + field + device.
                    # A command that names no field is held by the field its device is registered in.
                    scoped_halted, scoped_reason = await _consult_killswitch(
                        tenant_id,
                        field_id or device_field,
                        device_id,
                        command=cmd,
                        since=stop_since,
                    )
                    if scoped_halted:
                        sent = False
                        receipt_status = "failed"
                        device_reason = f"killswitch:{scoped_reason}"
                    else:
                        command_id, issued_at = _dispatch_wire_identity(item, payload, req_id)
                        # Bind recovery to the field checked by the registry and scoped switch.
                        bound_field = field_id or device_field
                        recorded_payload = (
                            {**payload, "field_id": bound_field} if bound_field else payload
                        )
                        # N4: the consumption measurement binds a command to its plan by this id.
                        # It comes from the claimed request (decision-service's own column), never
                        # from what the requester put in the command.
                        recorded_payload = _bind_execution_plan(recorded_payload, item)
                        recorded_payload.pop(_OPEN_TIME_FIELD, None)
                        if closing:
                            recorded_payload[_CLOSE_TIME_FIELD] = requested_us or None
                        elif requested_us and _end_close_enabled(FEATURE_ACTUATOR_END_CLOSE):
                            recorded_payload[_OPEN_TIME_FIELD] = requested_us
                        prepare = partial(
                            _prepare_publication,
                            tenant_id=tenant_id,
                            device_id=device_id,
                            command=cmd,
                            payload=recorded_payload,
                            command_id=command_id,
                            triggered_by=_DISPATCH_TRIGGERED_BY,
                            requested_us=requested_us,
                            window_end=window_end,
                            claim_end=claim_end,
                        )
                        if governed_open:
                            # The feed and claim are owner responses about the same immutable request.
                            # A name in the command payload never supplies this binding.
                            feed_authorization = item.get("dispatch_authorization_id")
                            authorization = claimed.get(
                                "dispatch_authorization_id", feed_authorization
                            )
                            if (
                                feed_authorization is not None
                                and authorization != feed_authorization
                            ) or (
                                authorization is not None
                                and (
                                    not isinstance(authorization, str)
                                    or not 1 <= len(authorization.strip()) <= 128
                                )
                            ):
                                return processed, True
                            named = {
                                "dispatch_authorization_id": authorization,
                                "execution_plan_id": recorded_payload.get("execution_plan_id"),
                                "run_opening": payload.get(automatic_run.OPENING_KEY),
                            }
                            water_check = partial(
                                _water_preopen_blocker,
                                client,
                                tenant_id=tenant_id,
                                field_id=bound_field,
                                device_id=device_id,
                                duration_ms=_wire_duration_ms(payload),
                                execution_request_id=req_id,
                                **{key: value for key, value in named.items() if value},
                            )
                            queue, sent, refusal = await _dispatch_governed_open(
                                tenant_id=tenant_id,
                                device_id=device_id,
                                field_id=bound_field,
                                command=cmd,
                                payload=payload,
                                command_id=command_id,
                                issued_at=issued_at,
                                requested_us=requested_us,
                                stop_since=stop_since,
                                window_end=window_end,
                                claim_end=claim_end,
                                prepare=prepare,
                                water_check=water_check,
                                claim_recheck=partial(
                                    _recheck_dispatch_claim,
                                    claim_request,
                                    tenant_id,
                                    device_id,
                                    req_id,
                                    authorization,
                                    requested_us,
                                ),
                            )
                            if refusal == _WATER_UNAVAILABLE:
                                return processed, True
                            if refusal is not None:
                                device_reason = refusal
                                nothing_sent = (
                                    refusal in _WATER_REFUSAL_REASONS
                                    and sent is False
                                    and queue is not None
                                    and queue.may_publish
                                )
                        else:
                            queue = await prepare()
                            sent = False
                        if queue is not None and not queue.may_publish:
                            if queue.reason == "existing_queued":
                                # Leave a request pending for its publisher's outcome or expiry.
                                continue
                            previously_published = queue.reason in (
                                "existing_published",
                                "existing_device_acked",
                            )
                            sent = previously_published or (
                                ACTUATOR_MODE == "simulation"
                                and queue.reason == "existing_simulated"
                            )
                        elif queue is not None:
                            if not governed_open:
                                sent = await send_mqtt_command(
                                    device_id,
                                    cmd,
                                    payload,
                                    command_id=queue.command_id,
                                    issued_at=issued_at,
                                    tenant_id=tenant_id,
                                    field_id=bound_field,
                                    publish_by=queue.publish_by,
                                )
                            unsent_close = closing and not sent and ACTUATOR_MODE != "disabled"
                            # The row of a CLOSE that was not sent stays queued for its next cycle.
                            if queue.recorded and not unsent_close:
                                await log_command(
                                    rule_id=None,
                                    device_id=device_id,
                                    command=cmd,
                                    payload=recorded_payload,
                                    status="sent" if sent else "failed",
                                    tenant_id=tenant_id,
                                    command_id=command_id,
                                    delivery_state=cd.state_after_publish(sent, ACTUATOR_MODE),
                                    triggered_by=_DISPATCH_TRIGGERED_BY,
                                )
                            closed_again = await _close_if_overtaken(
                                tenant_id, device_id, cmd, sent, queue, field_id=bound_field
                            )
                        receipt_status = "accepted" if sent else "failed"
                else:
                    sent = False
                    receipt_status = "failed"
                    unsent_close = closing and device_reason in _REGISTRY_UNREADABLE
                    if closing and device_reason in _NOT_THIS_TENANTS:
                        # Noted before anyone knew whose device it is. This tenant opens it neither.
                        _closes.pop((str(tenant_id).lower(), device_id), None)
            if unsent_close:
                logger.error(
                    "dispatched CLOSE %s to %s (tenant %s) was NOT confirmed as sent: %s; no "
                    "receipt is written, it is tried again in the next cycle",
                    req_id,
                    device_id,
                    tenant_id,
                    device_reason if queue is None else "publish failed",
                )
                continue
            receipt_payload = {
                "device_validation": device_reason,
                "adapter": _DISPATCH_ADAPTER_ID,
                "actuator_mode": ACTUATOR_MODE,
                "device_id": device_id,
                "command": cmd,
                "published": previously_published or (bool(sent) and ACTUATOR_MODE == "real"),
                "note": "published != physically executed — outcome verification is a separate step",
            }
            if queue is not None and queue.reason:
                receipt_payload.update(reason=queue.reason, command_id=queue.command_id)
            elif queue is not None and sent is None:
                receipt_payload.update(reason=cd.OUTCOME_UNKNOWN, command_id=queue.command_id)
            if closed_again:
                receipt_payload["closed_again"] = closed_again
        else:
            receipt_status = "failed"
            receipt_payload = {
                "adapter": _DISPATCH_ADAPTER_ID,
                "reason": (
                    f"refused_risk:{plan[1]}"
                    if plan[0] == "refused_risk"
                    else f"target_mismatch:{plan[1]}:{plan[2]}"
                    if plan[0] == "target_mismatch"
                    else f"unsupported_command:{plan[1]}"
                    if plan[0] == "unsupported_command"
                    else plan[0]
                ),
            }
        if receipt_status == "failed" and (nothing_sent or cd.proves_nothing_sent(receipt_payload)):
            receipt_payload["nothing_sent"] = True
        receipt = await _post(
            f"/v1/execution-requests/{req_id}/receipt",
            {
                "adapter_id": _DISPATCH_ADAPTER_ID,
                "delivery_token": delivery_token,
                "receipt_id": _receipt_id(req_id),
                "receipt_status": receipt_status,
                "receipt_payload": receipt_payload,
            },
        )
        if receipt.status_code == 200:
            processed += 1
            if (
                poll_closes is not None
                and plan[0] == "send"
                and device_reason == "superseded_by_close"
            ):
                processed += await poll_closes()
                last_close_poll = clock()
        else:
            logger.error(
                f"dispatch consumer: receipt HTTP {receipt.status_code} للطلب {req_id} — "
                "المطالبة مسجّلة والإيصال سيعاد في دورة لاحقة عبر نفس الـtoken لو أُعيد"
            )
    if poll_closes is not None and clock() - last_close_poll >= _DISPATCH_CLOSE_RECHECK_SEC:
        processed += await poll_closes()
    return processed, False


def _original_claim_end(asked_at: float, claim: dict, *, recovering: bool) -> float | None:
    """Use owner time elapsed since the first claim to bound this monotonic deadline."""
    replay = claim.get("replay")
    if type(replay) is not bool or (recovering and not replay):
        return None
    age = claim.get("claim_age_s")
    if "claim_age_s" not in claim and not replay:
        return asked_at + OPEN_CLAIM_MAX_AGE_SEC
    if type(age) not in (int, float) or not 0 <= age <= timedelta.max.total_seconds():
        return None
    # Count from before the query, so request latency never extends the original window.
    return asked_at + (OPEN_CLAIM_MAX_AGE_SEC - age)


async def _recheck_dispatch_claim(
    claim: Callable[[], Awaitable[httpx.Response]],
    tenant_id: str,
    device_id: str,
    request_id: str,
    authorization: str | None,
    requested_us: int,
) -> tuple[str | None, float | None, float | None]:
    """Replay this claim to discover an authoritative CLOSE before it reaches the actuator feed."""
    asked_at = asyncio.get_running_loop().time()
    try:
        async with asyncio.timeout(_DISPATCH_CLAIM_RECHECK_SEC):
            response = await claim()
            if response.status_code != 200:
                return _WATER_UNAVAILABLE, None, None
            current = response.json()
    except (httpx.HTTPError, TimeoutError, ValueError):
        return _WATER_UNAVAILABLE, None, None
    if (
        not isinstance(current, dict)
        or current.get("accepted") is not True
        or current.get("authoritative") is not True
        or current.get("persisted") is not True
        or current.get("replay") is not True
        or current.get("execution_request_id") != request_id
        or current.get("dispatch_authorization_id", authorization) != authorization
        or "later_close_requested_at" not in current
        or "plan_window_remaining_s" not in current
    ):
        return _WATER_UNAVAILABLE, None, None
    claim_end = _original_claim_end(asked_at, current, recovering=True)
    if claim_end is None:
        return _WATER_UNAVAILABLE, None, None
    later_close = current["later_close_requested_at"]
    if later_close is not None:
        if not isinstance(later_close, str):
            return _WATER_UNAVAILABLE, None, None
        moment = _requested_at({"requested_at": later_close})
        if moment is None:
            return _WATER_UNAVAILABLE, None, None
        closed_us = (moment - datetime(1970, 1, 1, tzinfo=UTC)) // timedelta(microseconds=1)
        if closed_us >= requested_us:
            _note_close(tenant_id, device_id, closed_us)
            return "superseded_by_close", None, claim_end
    remaining = current["plan_window_remaining_s"]
    if remaining is None:
        return None, None, claim_end
    if type(remaining) not in (int, float) or not abs(remaining) <= timedelta.max.total_seconds():
        return _WATER_UNAVAILABLE, None, None
    return None, asked_at + remaining, claim_end


async def _dispatch_governed_open(
    *,
    tenant_id: str,
    device_id: str,
    field_id: str,
    command: str,
    payload: dict,
    command_id: str,
    issued_at: str | None,
    requested_us: int,
    stop_since: datetime | None,
    window_end: float | None,
    claim_end: float | None,
    prepare: Callable[..., Awaitable[_Publication | None]],
    water_check: Callable[[], Awaitable[str | None]],
    claim_recheck: Callable[[], Awaitable[tuple[str | None, float | None, float | None]]],
) -> tuple[_Publication | None, bool | None, str | None]:
    """Publish a new governed OPEN only after two verdicts and its durable queue row."""
    try:
        queue = await prepare(existing_only=True)
    except ConnectionError as exc:
        logger.warning("Existing dispatch evidence unavailable for %s: %r", command_id, exc)
        return None, False, _WATER_UNAVAILABLE
    if queue is not None:
        # Reconstruct a previous outcome even when the owner cannot be reached.
        return queue, False, None
    if claim_end is None:
        return None, False, _WATER_UNAVAILABLE
    clock = asyncio.get_running_loop().time
    if clock() >= claim_end:
        return await prepare(), False, None
    blocker = await water_check()
    if clock() >= claim_end:
        return await prepare(), False, None
    if blocker == _WATER_UNAVAILABLE:
        return None, False, blocker
    if blocker is not None:
        # Reserve a terminal refusal too, so another replica cannot publish the same request
        # between proving a non-send and writing its receipt.
        return await prepare(), False, blocker

    duration = _wire_duration_ms(payload) / 1000
    original_claim_end = claim_end

    async def at_broker() -> bool | float:
        nonlocal queue, blocker, claim_end
        # If the broker's deadline interrupts the verdict, this is still a retryable pause.
        blocker = _WATER_UNAVAILABLE
        blocker = await water_check()
        if blocker is not None:
            return False
        blocker = _WATER_UNAVAILABLE
        blocker, refreshed_end, refreshed_claim_end = await claim_recheck()
        if refreshed_claim_end is not None:
            claim_end = min(original_claim_end, refreshed_claim_end)
        if blocker is not None:
            return False
        if claim_end is None or clock() >= claim_end:
            blocker = "claim_too_old"
            return False
        if refreshed_end is not None and clock() >= refreshed_end - duration:
            blocker = "duration_exceeds_plan_window"
            return False
        # Reserve only now: neither water nor Decision reads can strand a committed queue row.
        queue = await prepare(claim_end=claim_end)
        if queue is None or not queue.may_publish:
            return False
        try:
            if await _overtaking_close(tenant_id, device_id, queue) is not None:
                blocker = "superseded_by_close"
                return False
            halted, reason = await _consult_killswitch(
                tenant_id, field_id, device_id, command=command, since=stop_since
            )
        except Exception as exc:
            logger.warning("Final dispatch checks unavailable for %s: %r", command_id, exc)
            blocker = "prepublication_safety_unavailable"
            return False
        if halted:
            blocker = f"killswitch:{reason}"
            return False
        # A local CLOSE may have arrived while the switch was read.
        if await _closed_since(None, tenant_id, device_id, requested_us) is not None:
            blocker = "superseded_by_close"
            return False
        if refreshed_end is not None and clock() >= refreshed_end - duration:
            blocker = "duration_exceeds_plan_window"
            return False
        if queue.publish_by is not None and clock() >= queue.publish_by:
            blocker = "publish_window_elapsed"
            return False
        # Re-read the tighter proof at the actual transport handoff after this callback.
        deadline = min(claim_end, queue.publish_by if queue.publish_by is not None else claim_end)
        return min(deadline, refreshed_end - duration) if refreshed_end is not None else deadline

    deadline = min(clock() + OPEN_PUBLISH_WINDOW_SEC, original_claim_end)
    if window_end is not None:
        deadline = min(deadline, window_end - duration)
    sent = await send_mqtt_command(
        device_id,
        command,
        payload,
        command_id=command_id,
        issued_at=issued_at,
        tenant_id=tenant_id,
        field_id=field_id,
        publish_by=deadline,
        before_publish=at_broker,
    )
    if sent is False and claim_end is not None and clock() >= claim_end:
        # If a queue row was committed, that row carries the non-send proof. Keep the
        # receipt conservative. A lost broker confirmation is never changed into a refusal.
        blocker = (
            "publish_window_elapsed" if queue is not None and queue.recorded else "claim_too_old"
        )
    if queue is None and blocker != _WATER_UNAVAILABLE and sent is False:
        # Recheck the durable queue before reporting a terminal refusal. Another worker may
        # already own the row or have published this request.
        queue = await prepare(claim_end=claim_end)
    return queue, sent, blocker


async def dispatch_consumer_loop() -> None:
    """حلقة جسر القرار — تعمل فقط خلف FEATURE_DISPATCH_ACTUATOR وبتعيين مستأجرين صريح."""
    import httpx

    tenants = _dispatch_tenants(ACTUATOR_DISPATCH_TENANT_IDS)
    if not tenants:
        logger.warning(
            "FEATURE_DISPATCH_ACTUATOR مفعّل لكن ACTUATOR_DISPATCH_TENANT_IDS فارغ — "
            "لا مستأجرين للخدمة، الحلقة خاملة (لا تخمين مستأجرين)"
        )
        return
    allowlist = _parse_risk_allowlist(ACTUATOR_DISPATCH_RISK_ALLOWLIST)
    logger.info(
        f"🔌 dispatch consumer يعمل — {len(tenants)} مستأجر، كلّ {ACTUATOR_DISPATCH_POLL_SECONDS}s"
    )
    async with httpx.AsyncClient() as client:

        async def _tenant_loop(tenant_id: str) -> None:
            while True:
                try:
                    await run_dispatch_consumer_once(client, tenant_id, allowlist=allowlist)
                except Exception as exc:  # noqa: BLE001 — دورة فاشلة لا تقتل الحلقة
                    logger.error(f"dispatch consumer ({tenant_id}): {exc}")
                await asyncio.sleep(ACTUATOR_DISPATCH_POLL_SECONDS)

        # One loop per tenant: a tenant's slow openings do not delay another tenant's CLOSE.
        await asyncio.gather(*(_tenant_loop(tenant_id) for tenant_id in tenants))


DATABASE_URL = os.getenv("DATABASE_URL", "")
REDIS_URL = os.getenv("REDIS_URL", "")
_JWT_PUBLIC = os.getenv("JWT_PUBLIC_KEY", "")
JWT_SECRET = _JWT_PUBLIC if _JWT_PUBLIC else os.getenv("JWT_SECRET", "")
JWT_ALGORITHM = "RS256" if _JWT_PUBLIC else "HS256"
# المُصدِرون الداخليّون المسموح بهم — يُفرَض بعد فكّ التوكن (تدقيق B: iss لم يُفحَص).
_ALLOWED_ISS = {"sahool-auth", "sahool-platform"}

# تحصين الإنتاج (fail-closed، تماثُل مع auth/المنصّة): RS256 إلزاميّ — HS256 سرّ متماثل
# مشترَك لا يُنهي shared trust domain (أيّ خدمة تحمله تُزوّر توكناً). في الإنتاج بلا
# JWT_PUBLIC_KEY نرفض الإقلاع ما لم يُعطَّل صراحةً (مهرب ترحيل SAHOOL_ALLOW_HS256_IN_PROD=1).
if (
    not os.getenv("JWT_PUBLIC_KEY", "").strip()
    and os.getenv("SAHOOL_ENV", "development").strip().lower() == "production"
    and os.getenv("SAHOOL_ALLOW_HS256_IN_PROD", "").strip().lower()
    not in {"1", "true", "yes", "on"}
):
    raise RuntimeError(
        "RS256 مطلوب في الإنتاج: اضبط JWT_PUBLIC_KEY (HS256 لا يُنهي shared trust domain). "
        "للترحيل المؤقّت فقط: SAHOOL_ALLOW_HS256_IN_PROD=1."
    )

# نافذة إزالة التكرار (Saga / idempotency): لا يُعاد إطلاق نفس الأمر الفعّال
# خلال هذه المدّة بالثواني. قابلة للضبط عبر البيئة، الافتراضيّ 60ث.
ACTUATOR_DEDUP_WINDOW_SEC = float(os.getenv("ACTUATOR_DEDUP_WINDOW_SEC", "60"))

# وضع إزالة التكرار (الإغلاق المرن، PR #393): local (افتراضيّ — داخل العمليّة، السلوك الحاليّ)
# | shadow (يستشير المخزن العنقوديّ ويرصد التباين، لكنّ المحلّيّ يقرّر) | cluster (العنقوديّ
# يحسم cluster-safe، fail-soft للمحلّيّ عند تعذّره). يُغلق فجوة dict المحلّيّ per-replica دون كسر.
ACTUATOR_IDEMPOTENCY_MODE = resolve_idempotency_mode(os.getenv("ACTUATOR_IDEMPOTENCY_MODE"))
# مقاييس المراقبة (Observe قبل Enforce): عدّ القرارات حسب المفتاح (local/cluster_skip/divergence…).
_IDEM_METRICS: dict[str, int] = {}

# ذاكرة إزالة التكرار داخل العمليّة: مفتاح الأمر → آخر زمن إطلاق (time.monotonic).
# ملاحظة صدق: هذا حارس داخل العمليّة (per-replica) لا على مستوى العنقود؛ مع عدّة نُسَخ قد
# يُطلَق الأمر مرّةً لكلّ نسخة. لذا يُكمَّل بمخزن عنقوديّ دائم (actuator_command_dedup، v81)
# تحت ACTUATOR_IDEMPOTENCY_MODE — هذا الـdict يبقى مساراً محلّيّاً/احتياطيّاً (fail-soft).
_dedup_last_fired: dict[tuple[str, str, str, str], float] = {}

# A3: بداية استمرار شرط القاعدة (tenant, field, rule_id) → time.monotonic(). داخل العمليّة
# كـ_dedup_last_fired؛ إعادة تشغيلٍ تُصفّرها (أي تُؤخّر الإطلاق، لا تُعجّله — الاتّجاه الآمن).
# ومعها زمنُ آخر قراءةٍ طابقت: ما بين قراءتين متباعدتين لم يره أحد.
_trigger_since: dict[tuple[str, str, str], tuple[float, float]] = {}

_pool: asyncpg.Pool | None = None


# ══════════════════════════════════════════════════════════════
# مصادقة (أمان السلامة الفيزيائيّة): التحكّم بالأجهزة يتطلّب توكناً صالحاً
# والهويّة تُشتقّ من التوكن المُتحقَّق لا من جسم الطلب.
# ══════════════════════════════════════════════════════════════
def _verify_token(authorization: str | None = Header(None)) -> dict:
    # افشل بأمان: لا سرّ → لا تشغيل (HS256 بمفتاح فارغ يقبل تزويراً)
    if not JWT_SECRET or len(JWT_SECRET) < 32:
        raise HTTPException(503, "JWT_SECRET غير مضبوط — التحكّم بالأجهزة معطّل بأمان")
    if not authorization or not authorization.startswith("Bearer "):
        raise HTTPException(401, "توكن مطلوب للتحكّم بالأجهزة")
    token = authorization.split(" ", 1)[1]
    try:
        # JWT-DECODE-OUTSIDE-SHARED-SECURITY-01: the last decode outside shared.security. The
        # shared verifier pins one algorithm, enforces aud=sahool, and applies the access-token
        # claim policy in the same observe/enforce mode as every other service.
        payload = decode_access_token(
            token, JWT_SECRET, algorithm=JWT_ALGORITHM, site="actuator-service"
        )
    except Exception as e:
        raise HTTPException(401, "توكن غير صالح") from e
    # تدقيق B: افرض المُصدِر بعد فكّ ناجح — مُصدِر مجهول ⇒ 401 كتوكن غير صالح.
    if payload.get("iss") not in _ALLOWED_ISS:
        raise HTTPException(401, "مُصدِر التوكن غير مسموح")
    if not payload.get("sub") or not payload.get("tenant_id"):
        raise HTTPException(401, "توكن ناقص الحقول الأساسيّة")
    return payload


# أدوار التحكّم الفيزيائيّ بالأجهزة — تطابق صلاحيّة المنصّة DEVICE_MANAGE
# (owner/manager فقط؛ agronomist/worker/viewer لهم DEVICE_VIEW لا MANAGE).
# السلامة الفيزيائيّة: تشغيل صمّام/مضخّة قرار إدارة لا قراءة.
_DEVICE_CONTROL_ROLES = {"owner", "manager"}


_revocation_client_cache: list = []


def _revocation_client():
    """Lazily built Redis client for auth's revocation keys; ``None`` when none is configured.

    Built on first use, never at import: the service starts without the store (the reason S5
    was held back), and only a physical action is refused while revocation cannot be checked.
    """
    if _revocation_client_cache:
        return _revocation_client_cache[0]
    client = build_revocation_client()
    _revocation_client_cache.append(client)
    return client


async def _assert_token_may_act(claims: dict) -> None:
    """S5 for the physical consumer: a revoked or floor-expired token cannot move a device.

    ACTUATOR-SERVICE-IGNORES-JWT-REVOCATION-01: a manager who logged out, or whose role was
    lowered, kept opening valves until the token expired. Fail-closed in production: unknown
    revocation state means 503, not a command. Outside production with no store configured
    the check is skipped (local development has no auth Redis), and that is logged.
    """
    production = os.getenv("SAHOOL_ENV", "development").strip().lower() in {"production", "prod"}
    try:
        client = _revocation_client()
        if client is None and not production:
            logger.warning("token revocation not checked: no revocation store (non-production)")
            return
        # Blocking Redis round-trips (2 s timeouts) run off the event loop.
        reason = await asyncio.to_thread(revocation_reason, client, claims)
    except RevocationUnavailable as exc:
        raise HTTPException(
            503, "تعذّر التحقّق من إبطال التوكن — التحكّم بالأجهزة معطّل بأمان"
        ) from exc
    except Exception as exc:  # noqa: BLE001 - building the client failed: state unknown
        raise HTTPException(
            503, "تعذّر التحقّق من إبطال التوكن — التحكّم بالأجهزة معطّل بأمان"
        ) from exc
    if reason is not None:
        raise HTTPException(401, "التوكن مُبطَل")


async def _authorize_device_control(
    claims: dict, device_id: str, command: str | None = None
) -> str | None:
    """يحرس التحكّم الفيزيائيّ: فحص الدور + ملكيّة الجهاز للمستأجر (fail-closed).

    أمان السلامة الفيزيائيّة + عزل المستأجرين:
      • الدور: لا يُشغّل الأجهزةَ إلّا owner/manager (مطابقة DEVICE_MANAGE) — viewer/
        worker/agronomist ⇒ 403.
      • الملكيّة: device_id يجب أن يخصّ مستأجِر التوكن (iot_devices.tenant_id) — وإلّا
        يستطيع مستأجِر A تشغيل جهاز مستأجِر B (كسر عزل + خطر فيزيائيّ). غير موجود/لمستأجِر
        آخر ⇒ 404 (لا تسريب وجود عابر للمستأجرين).
      • fail-closed: تعذّر التحقّق من القاعدة (لا pool/خطأ) ⇒ 503، لا تشغيل بلا تحقّق.

    **ويُرجِع `field_id` الجهاز** (``MANUAL-COMMAND-KILLSWITCH-SCOPE-BLIND-01``): مسار
    `/v1/command` كان يستشير المفتاح بلا حقل، و``match_killswitch`` يشترط
    ``field_id is not None`` لمطابقة صفٍّ بنطاق ``field`` — فمفتاحٌ يوقف **حقلاً بأكمله**
    كان يحجب مسارَي القواعد والإرسال ولا يحجب اليدويّ، **والفارق غير مرئيّ في الاستجابة**
    (الأمر ينجح بـ200 كأنّ لا مفتاح). والحقل يُقرأ من **نفس الاستعلام** القائم — إعادة
    استعمال لا استعلام ثانٍ. وجهازٌ بلا حقل يُرجِع ``None``: محكومٌ بنطاقَي المستأجِر
    والصمّام، وهو **صحيح لا ثغرة** — لا حقل له.
    """
    role = str(claims.get("role", "")).strip().lower()
    if role not in _DEVICE_CONTROL_ROLES:
        raise HTTPException(403, "الدور لا يملك صلاحيّة التحكّم بالأجهزة (owner/manager فقط)")
    await _assert_token_may_act(claims)

    tenant_id = str(claims["tenant_id"])

    def _close_from_cache(cause: Exception | None = None) -> str | None:
        # F2: a CLOSE to a device this tenant owned at the last successful read is not refused
        # because the registry is down. Ownership is still checked, against that read.
        cached = _cached_close_target(device_id, tenant_id) if is_safe_direction(command) else None
        if cached is None:
            raise HTTPException(503, "تعذّر التحقّق من ملكيّة الجهاز — التحكّم معطّل بأمان") from cause
        logger.warning(
            "CLOSE authorized from the last registry read (registry unavailable): "
            "tenant=%s device=%s",
            tenant_id,
            device_id,
        )
        return cached["field_id"]

    if not _pool:
        # لا يمكن التحقّق من ملكيّة الجهاز بلا قاعدة ⇒ ارفض (لا تشغيل أعمى) — إلّا إغلاقاً لجهازٍ معروف.
        return _close_from_cache()
    try:
        # iot_devices is FORCE RLS: without the tenant context the restricted role sees no
        # device at all, and every manual command, a CLOSE included, answered 404.
        async with _db() as conn:
            async with conn.transaction():
                await _set_tenant(conn, tenant_id)
                row = await conn.fetchrow(
                    "SELECT tenant_id::text AS tenant_id, field_id::text AS field_id "
                    "FROM iot_devices WHERE device_id = $1",
                    device_id,
                )
    except HTTPException:
        raise
    except Exception as e:  # noqa: BLE001 — خطأ قاعدة ⇒ fail-closed (إلّا إغلاقاً لجهازٍ معروف)
        return _close_from_cache(e)
    # This read does not select the type: keep a type only if the same owner was read with it.
    prior = _device_cache.get(device_id) or {}
    _remember_device(
        tenant_id,
        device_id,
        None
        if row is None
        else {
            "tenant_id": row["tenant_id"],
            "type": prior.get("type", "") if prior.get("tenant_id") == row["tenant_id"] else "",
            "field_id": row["field_id"],
        },
    )
    # غير موجود أو لمستأجِر آخر ⇒ 404 موحّد (لا تمييز يكشف وجود أجهزة مستأجِر آخر).
    owner_tenant = row["tenant_id"] if row is not None else None
    if owner_tenant is None or owner_tenant != tenant_id:
        raise HTTPException(404, "الجهاز غير موجود")
    field_id = row["field_id"]
    return str(field_id) if field_id is not None else None


# ══════════════════════════════════════════════════════════════
# MQTT Command Publisher
# ══════════════════════════════════════════════════════════════
def _parse_mqtt_broker_url(url: str) -> tuple[str, int]:
    """Extract the MQTT host/port; mqtts uses 8883 and the verified TLS context."""
    return mqtt_endpoint(url)


# ── مفردات الأوامر الكنسيّة ⇒ صيغة البرنامج الثابت (ACTUATOR-COMMAND-VOCABULARY, A4) ──
# البرنامج الثابت (firmware/esp32_mesh_gateway.ino) يفهم OPEN/CLOSE فقط، والمنصّة تُصدر
# open_valve/close/irrigate… فكان الأمر يُنشَر ويُسجَّل «accepted» والصمّام لا يتحرّك.
# The firmware understands OPEN/CLOSE only; translate here, at the MQTT boundary, once.
# أمرٌ مجهول ⇒ رفضٌ قبل النشر (لا تخمين أمرٍ فيزيائيّ).
_FIRMWARE_WIRE_COMMANDS = {
    "open": "OPEN",
    "open_valve": "OPEN",
    "on": "OPEN",
    "start": "OPEN",
    "start_irrigation": "OPEN",
    "irrigate": "OPEN",
    "close": "CLOSE",
    "close_valve": "CLOSE",
    "off": "CLOSE",
    "stop": "CLOSE",
    "stop_irrigation": "CLOSE",
}
# أمرُ «جرعة» لا «حالة»: بلا مدّة صريحة يصير فتحاً حتّى سقف الأمان — يُرفض لا يُخمَّن.
_DOSE_COMMANDS = frozenset({"irrigate"})
# يطابق VALVE_MAX_OPEN_MS في البرنامج الثابت: مدّة أطول تُقصّ هناك بصمت ⇒ تُرفض هنا.
# رقمٌ واحد في ``shared/actuation_duration.py`` يقرؤه decision-service أيضاً (ADR-0048).
ACTUATOR_MAX_OPEN_SEC = MAX_OPEN_DURATION_SEC
# `duration_sec` هو الحقل الكنسيّ الوحيد الذي يُترجَم إلى `duration_ms` الموقَّعة. وهذه
# تهجئاتٌ أخرى للمدّة (الحقل ⇒ معامل التحويل إلى ثوانٍ): لا تُحوَّل هنا ضمنيّاً — التحويل
# صريحٌ عند المصدر — فوحدُها على OPEN رفضٌ مُسمّى، ومع `duration_sec` يجب أن تطابقه.
_NON_CANONICAL_DURATION_FIELDS = (
    ("duration_seconds", 1.0),
    ("duration_min", 60.0),
    ("duration_mins", 60.0),
    ("duration_minutes", 60.0),
    ("durationMinutes", 60.0),
    ("minutes", 60.0),
)


def _duration_field_conflict(payload: dict, duration) -> str | None:
    """دالّة نقيّة: سببُ رفض تهجئات المدّة غير الكنسيّة على OPEN، أو ``None``."""
    present = [(k, f) for k, f in _NON_CANONICAL_DURATION_FIELDS if payload.get(k) is not None]
    if not present:
        return None
    if duration is None:
        return f"non_canonical_duration_field:{present[0][0]}"
    if isinstance(duration, bool) or not isinstance(duration, int | float):
        return None  # يُرفَض `invalid_duration_sec` أدناه
    for key, factor in present:
        other = payload[key]
        if isinstance(other, bool) or not isinstance(other, int | float):
            return "conflicting_duration_fields"
        if not math.isclose(float(other) * factor, float(duration), rel_tol=0.0, abs_tol=1e-6):
            return "conflicting_duration_fields"
    return None


def _canonical_command(command: str | None) -> str:
    """Pure: the one form of a command that is stored, compared and translated.

    ``str.strip`` removes every Unicode space (tab, NBSP, …). SQL ``btrim`` removes only the
    characters it is given, so a command stored as it was sent could be OPEN here and unknown
    to a query. ``_sql_canonical_command`` applies the same form to rows stored before this rule.
    """
    return str(command or "").strip().lower()


def _json_fields(payload: dict | None) -> tuple[dict, list[str]]:
    """Pure: the fields a jsonb column and the device can carry, and the names of the others:
    NaN or Infinity anywhere, a lone surrogate or a NUL character.

    Python reads and writes them; PostgreSQL's jsonb and the device's parser refuse the whole
    document. ``1e999`` in valid JSON arrives here as Infinity too.
    """
    kept, dropped = {}, []
    for key, value in (payload or {}).items():
        try:
            text = json.dumps({key: value}, allow_nan=False, ensure_ascii=False)
            text.encode()  # a lone surrogate raises UnicodeEncodeError, a ValueError
            if "\\u0000" in text.replace("\\\\", ""):
                raise ValueError("NUL character")
        except (ValueError, RecursionError):
            dropped.append(key)
        else:
            kept[key] = value
    return kept, dropped


def _to_firmware_wire(command: str, payload: dict | None) -> tuple[str | None, str]:
    """دالّة نقيّة: أمرٌ منطقيّ ⇒ ``(wire_cmd, "ok")`` أو ``(None, reason)`` (رفضٌ قبل النشر)."""
    canon = _canonical_command(command)
    wire = _FIRMWARE_WIRE_COMMANDS.get(canon)
    if wire is None:
        return None, f"unknown_command:{canon or '-'}"
    # ACTUATOR-OPEN-WITHOUT-DURATION-01 (ADR-0048): الإغلاق/الإيقاف لا تمسّه قاعدة المدّة أبداً —
    # هو الحالة الآمنة، ومدّةٌ فاسدة أو زائدة على حمولته لا تحجبه (لا تُرسَل على السلك أصلاً).
    if wire == "CLOSE":
        return wire, "ok"
    if not isinstance(payload, dict | None):
        return None, "invalid_payload"
    duration = (payload or {}).get("duration_sec")
    # لا مدّة افتراضيّة صامتة: `duration_minutes` وحدها لا تصير 30 دقيقة ولا تُخمَّن ثوانيها،
    # ومدّتان متعارضتان لا يُختار أحدُهما.
    conflict = _duration_field_conflict(payload or {}, duration)
    if conflict is not None:
        return None, conflict
    if duration is None and canon in _DOSE_COMMANDS:
        return None, "dose_command_requires_duration_sec"
    # كلُّ OPEN يحتاج مدّةً صريحة يُغلِق الجهاز بعدها: رقمٌ JSON صحيحٌ موجب ≤ سقف البرنامج الثابت.
    # والنصّ مرفوض: البرنامج الثابت يقرأ المدّة رقماً، والنصّ يصير 0 هناك بصمت.
    refusal = open_duration_refusal(duration)
    if refusal is not None:
        return None, refusal
    if _json_fields(payload)[1]:
        return None, "payload_not_storable_as_json"
    return wire, "ok"


def _wire_payload_for(wire_cmd: str, payload: dict | None) -> dict:
    """نقيّ: الحمولة كما تُرسَل. CLOSE بلا حمولة؛ OPEN كما هي (مدّتها مُتحقَّقة).

    The device reads nothing from a CLOSE payload. Its MQTT buffer is 1024 bytes and a longer
    message is dropped without an answer, so a CLOSE carries none of the requester's fields: they
    are kept in the record only. The signature covers no payload field but the duration.
    """
    return {} if wire_cmd == "CLOSE" else dict(payload or {})


def _wire_duration_ms(payload: dict | None) -> int:
    """المدّة التي يُغلِق بعدها الجهاز، بالملّي ثانية الصحيحة؛ 0 = لا مدّة (السقف وحده).

    تُقرَّب **لأعلى** وبحدٍّ أدنى ١: مدّةٌ موجبة دون الملّي ثانية كانت تُقتطَع في الجهاز
    إلى 0، و0 يعني «لا مؤقّت» فيبقى الصمّام مفتوحاً حتّى سقف الأمان (30 دقيقة).
    """
    duration = (payload or {}).get("duration_sec")
    if isinstance(duration, bool) or not isinstance(duration, int | float):
        return 0
    try:
        seconds = float(duration)
    except OverflowError:
        return 0
    if not math.isfinite(seconds) or seconds <= 0:
        return 0
    return max(1, math.ceil(seconds * 1000))


def _build_wire_message(
    wire_cmd: str,
    payload: dict,
    *,
    ts: str,
    secret: str,
    command_id: str | None = None,
) -> str:
    """دالّة نقيّة: رسالة MQTT **v1 (legacy)** — للأجهزة المُدرَجة في ACTUATOR_LEGACY_V1_DEVICES فقط.

    التوقيع HMAC(secret, cmd|ts|duration_ms) على **صيغة السلك** (يطابق verifyCmdHmac)،
    و``ts`` هو مفتاح إزالة التكرار في البرنامج الثابت — فإعادة النشر بنفس ``ts`` تُكتشَف
    مكرّرة (A5). المدّة داخل التوقيع: البرنامج الثابت صار يُغلِق بها (A7)، فمدّةٌ غير موقَّعة
    كانت تُمدَّد بتعديل الرسالة إلى سقف الأمان دون أن يبطل التوقيع. ويقرأ الجهاز
    ``duration_ms`` الموقَّعة وحدها، لا ``duration_sec``.
    """
    duration_ms = _wire_duration_ms(payload)
    wire_payload = dict(payload or {})
    if duration_ms:
        wire_payload["duration_ms"] = duration_ms
    sig = ""
    if secret:
        sig = hmac.new(
            secret.encode(), f"{wire_cmd}|{ts}|{duration_ms}".encode(), hashlib.sha256
        ).hexdigest()
    body = {"cmd": wire_cmd, "payload": wire_payload, "ts": ts, "sig": sig}
    if command_id:
        body["id"] = command_id
    return json.dumps(body)


# ── R-C2: protocol v2 (per-device key, bound message, persisted counter) ──────────
# v1 (``_build_wire_message``) signed ``cmd|ts|duration_ms`` with ONE ``CMD_HMAC_SECRET`` for
# every device, so a captured command replayed onto another tenant's valve, and onto the same
# valve after a reboot. v2 lives in ``cmd_signing_v2.py``; v1 is kept only for devices the
# operator lists in ``ACTUATOR_LEGACY_V1_DEVICES`` (unflashed units, one warning per send).
_LIVE_CTR = cs.LiveCounter()


def _signing_plan(device_id: str, tenant_id: str | None) -> cs.SigningPlan:
    return cs.plan_signing(
        device_id,
        tenant_id=str(tenant_id or ""),
        master_key=os.getenv("CMD_HMAC_MASTER_KEY", ""),
        legacy_devices=cs.parse_legacy_devices(os.getenv("ACTUATOR_LEGACY_V1_DEVICES")),
        legacy_secret=os.getenv("CMD_HMAC_SECRET", ""),
    )


def _build_wire_message_v2(
    wire_cmd: str,
    payload: dict,
    *,
    tenant_id: str,
    device_id: str,
    field_id: str,
    command_id: str,
    issued_at: str | None,
    now: datetime,
    close_ctr: int | None = None,
) -> str:
    """The v2 wire message (``cmd_signing_v2.build_command``). Raises ``cs.SigningError``.

    ``close_ctr``: the counter of a CLOSE that ends one given OPEN (``_end_close_ctr``).
    """
    master = os.getenv("CMD_HMAC_MASTER_KEY", "")
    tenant = cs.canonical_tenant(tenant_id)
    device = str(device_id).strip()
    key = cs.derive_device_key(master, tenant, device)
    now_ms = int(now.timestamp() * 1000)
    # A5 + review H1: an OPEN republish keeps its stable counter (dropped as replay); a CLOSE
    # is always newer than anything sent before it, so the device never drops it.
    stable = cs.stable_counter(issued_at, command_id) if issued_at else None
    if wire_cmd == "CLOSE" and close_ctr is not None:
        ctr = close_ctr
    else:
        ctr = cs.dispatch_counter(wire_cmd, stable, _LIVE_CTR, now_ms)
    expiry_ms = cs.resolve_expiry_seconds(os.getenv("ACTUATOR_CMD_EXPIRY_SECONDS")) * 1000
    body = cs.build_command(
        key,
        tenant=tenant,
        device=device,
        field=str(field_id).strip(),
        command_id=command_id,
        cmd=wire_cmd,
        payload=payload,
        duration_ms=_wire_duration_ms(payload),
        iat=now_ms,
        exp=now_ms + expiry_ms,
        ctr=ctr,
    )
    return json.dumps(body)


async def _device_field(tenant_id: str, device_id: str) -> str | None:
    """The device's field from the registry (iot_devices) — the field the device is bound to."""
    try:
        record = await _registry_device(tenant_id, device_id)
    except Exception as exc:  # noqa: BLE001 — fail closed: no field, no v2 signature
        logger.error(f"v2 signing: device registry unavailable for {device_id}: {exc}")
        return None
    if not record or str(record.get("tenant_id") or "") != str(tenant_id):
        return None
    return str(record.get("field_id") or "").strip() or None


async def send_mqtt_command(
    device_id: str,
    command: str,
    payload: dict,
    *,
    command_id: str | None = None,
    issued_at: str | None = None,
    tenant_id: str | None = None,
    field_id: str | None = None,
    publish_by: float | None = None,
    close_ctr: int | None = None,
    before_publish: Callable[[], Awaitable[bool | float]] | None = None,
) -> bool | None:
    """Publish one command. ``True``: the broker confirmed it (or simulation). ``False``: it was
    **not** handed to the broker. ``None``: it was handed over and no confirmation came, so the
    device may still have received it; the caller must not record that as a failure.

    ``publish_by`` (event-loop clock, from ``_prepare_publication``) is the last moment an OPEN
    may be handed over. A later OPEN is dropped: the hold on the next OPEN counts from that
    moment. A CLOSE has no such limit. If the callback returns a clock deadline, it can only
    shorten the handoff window.
    """
    # وضع المُشغِّل (الإغلاق المرن): يتفرّع السلوك حسب ACTUATOR_MODE مع حفظ التوقيع/المستدعين.
    if ACTUATOR_MODE == "disabled":
        # لا عمليّة — السلوك الحاليّ عند غياب الوسيط (يُعيد False).
        logger.debug(f"المُشغِّل معطّل (disabled) — تخطّي الأمر إلى {device_id}: {command}")
        return False
    # A4: الترجمة والرفض **قبل** أيّ نشر — وقبل المحاكاة أيضاً كي لا تُعلن نجاحاً لأمرٍ
    # لن يفهمه الجهاز.
    wire_cmd, wire_reason = _to_firmware_wire(command, payload)
    if wire_cmd is None:
        logger.error(f"أمر مرفوض قبل النشر إلى {device_id}: {command} ({wire_reason})")
        return False
    payload = _wire_payload_for(wire_cmd, payload)
    if ACTUATOR_MODE == "simulation":
        # محاكاة صريحة: لا نشر MQTT. نُعيد نجاحاً موسوماً (simulated=true) ونُسجّل log
        # كي تبقى السلسلة كاملة (command → ledger → simulated_ack) دون وسيط حقيقيّ.
        # صدق: هذا أثرٌ محاكى لا تنفيذ فيزيائيّ — لا تحرّك الصمّام/المضخّة فعليّاً.
        logger.info(
            f"SIMULATION → {device_id}: {command}→{wire_cmd} "
            "(simulated=true، لا نشر MQTT، لا تنفيذ فيزيائيّ)"
        )
        return True
    topic = f"sahool/actuator/{device_id}/command"
    # R-C2: choose the protocol per device, fail closed. No key ⇒ nothing is published.
    plan = _signing_plan(device_id, tenant_id)
    if plan.mode == "refuse":
        logger.error(f"command to {device_id} not published: {plan.reason} (fail-closed)")
        return False
    if plan.mode == "v1":
        logger.warning(
            f"LEGACY v1 signature for {device_id} (ACTUATOR_LEGACY_V1_DEVICES): shared secret, "
            "no tenant/device binding, no persisted replay counter — reflash to v2"
        )
        # A5: إعادة النشر (استرداد) تحمل ts الأصليّ لا ts جديداً، وإلّا لا يكشفها البرنامج الثابت.
        ts = issued_at or datetime.now(UTC).isoformat()
        message = _build_wire_message(
            wire_cmd,
            payload,
            ts=ts,
            secret=os.getenv("CMD_HMAC_SECRET", ""),
            command_id=command_id,
        )
    else:
        if not tenant_id:
            logger.error(f"command to {device_id} not published: v2 needs the tenant (fail-closed)")
            return False
        field = (field_id or "").strip() or await _device_field(tenant_id, device_id)
        if not field and wire_cmd == "CLOSE":
            # F2: the field is part of the signed v2 message. A CLOSE may take it from the last
            # successful registry read of a device this tenant owns; an OPEN may not.
            cached = _cached_close_target(device_id, tenant_id)
            field = cached["field_id"] if cached else None
        if not field:
            logger.error(f"command to {device_id} not published: v2 needs the device field")
            return False
        try:
            message = _build_wire_message_v2(
                wire_cmd,
                payload,
                tenant_id=tenant_id,
                device_id=device_id,
                field_id=field,
                command_id=command_id or cd.new_command_id(),
                issued_at=issued_at,
                now=datetime.now(UTC),
                close_ctr=close_ctr,
            )
        except cs.SigningError as exc:
            logger.error(f"command to {device_id} not published: {exc} (fail-closed)")
            return False
    clock = asyncio.get_running_loop().time
    deadline = None
    if wire_cmd == "OPEN":
        deadline = clock() + OPEN_PUBLISH_WINDOW_SEC if publish_by is None else publish_by
    handed_over = confirmed = False
    try:
        # Inside the try: a malformed broker URL is a failed send (False, logged and
        # receipted by the caller), not an exception that skips the failure record.
        host, port = _parse_mqtt_broker_url(MQTT_BROKER_URL)
        async with (
            asyncio.timeout_at(deadline),
            MQTTClient(
                host, port=port, **_mqtt_auth_kwargs(), **_mqtt_transport_kwargs()
            ) as client,
        ):
            if deadline is not None and clock() >= deadline:
                raise TimeoutError("the publish window of this OPEN has ended")
            if wire_cmd == "OPEN" and before_publish is not None:
                gate = await before_publish()
                if not gate:
                    return False
                if type(gate) is float:
                    deadline = min(deadline, gate) if deadline is not None else gate
            if deadline is not None and clock() >= deadline:
                raise TimeoutError("the publish window of this OPEN has ended")
            handed_over = True
            # QoS 1 (A7): الأمر يُقَرّ من الوسيط؛ لا retain (أمرٌ قديم لا يُعاد على كلّ اشتراك).
            await client.publish(topic, message, qos=1)
            confirmed = True
            logger.info(f"MQTT → {device_id}: {command}")
    except Exception as e:
        if confirmed:
            # The broker had already confirmed the message; only the disconnect failed.
            logger.warning(f"MQTT disconnect failed after a publish to {device_id}: {e}")
        elif handed_over:
            logger.error(f"MQTT outcome unknown for {device_id} (no broker confirmation): {e}")
            return None
        else:
            logger.error(f"MQTT failed for {device_id}: {e}")
            return False
    return True


# ══════════════════════════════════════════════════════════════
# إزالة التكرار (Idempotency) — حارس داخل العمليّة
# ══════════════════════════════════════════════════════════════
def _dedup_should_fire(
    key: tuple[str, str, str, str],
    now: float,
    window_sec: float,
    store: dict[tuple[str, str, str, str], float],
) -> bool:
    """دالّة قرار نقيّة (قابلة للاختبار بزمن مُموَّه): هل يُسمح بإطلاق هذا الأمر؟

    - `key`: (tenant_id, field_id, device_id, command) — الأمر الفعّال.
    - `now`: زمن أحاديّ الاتّجاه (time.monotonic) للمقارنة.
    - تُعيد True وتُحدّث آخر زمن إطلاق إن مرّت `window_sec` منذ آخر إطلاق
      (أو لم يُطلَق من قبل)، وإلّا False (مكرّر ضمن النافذة).
    - تُنظّف المدخلات الأقدم من النافذة في كلّ فحص لمنع نموّ الذاكرة بلا حدّ.
    """
    # تنظيف المدخلات القديمة (أقدم من النافذة) — يبقي القاموس صغيراً.
    if window_sec > 0:
        stale = [k for k, ts in store.items() if (now - ts) >= window_sec]
        for k in stale:
            del store[k]

    last = store.get(key)
    if last is not None and window_sec > 0 and (now - last) < window_sec:
        return False  # مكرّر ضمن نافذة التهدئة — تخطَّ الإطلاق
    store[key] = now
    return True


def _cluster_dedup_key(tenant_id: str, field_id: str, device: str, cmd: str) -> str:
    """المفتاح الفعّال للمخزن العنقوديّ (نصّ): tenant:field:device:command."""
    return f"{tenant_id}:{field_id}:{device}:{cmd}"


async def _cluster_should_fire(
    tenant_id: str, field_id: str, device: str, cmd: str, window_sec: float
) -> tuple[bool, bool]:
    """فحص-وتثبيت ذرّيّ عنقوديّ عبر القاعدة (cluster-safe) ⇒ (يُطلَق؟، المخزن متاح؟).

    INSERT … ON CONFLICT … DO UPDATE … WHERE last_fired_at < now()-window RETURNING:
    صفّ عائد ⇒ امتلكنا فتحة الإطلاق (جديد أو مرّت النافذة) ⇒ يُطلَق. لا صفّ ⇒ مكرّر ضمن
    النافذة عبر **كلّ** النُّسَخ ⇒ تخطٍّ (يمنع التنفيذ المزدوج). يضبط app.current_tenant
    قبل الاستعلام (RLS). **fail-soft**: تعذّر القاعدة ⇒ (False, available=False) ليتولّى
    decide_fire الرجوع المحلّيّ — لا نوقف الفعل الميدانيّ كلّيّاً لعطل قاعدة.
    """
    if not _pool:
        return False, False
    key = _cluster_dedup_key(tenant_id, field_id, device, cmd)
    try:
        async with _db() as conn:
            async with conn.transaction():
                await conn.execute(
                    "SELECT set_config('app.current_tenant', $1, true)", str(tenant_id)
                )
                got = await conn.fetchval(
                    """INSERT INTO actuator_command_dedup (dedup_key, tenant_id, last_fired_at)
                       VALUES ($1, $2::uuid, now())
                       ON CONFLICT (dedup_key) DO UPDATE SET last_fired_at = now()
                         WHERE actuator_command_dedup.last_fired_at
                               < now() - make_interval(secs => $3)
                       RETURNING dedup_key""",
                    key,
                    str(tenant_id),
                    float(window_sec),
                )
        return (got is not None), True
    except Exception as e:  # noqa: BLE001 — fail-soft: عطل المخزن لا يوقف الفعل (رجوع محلّيّ)
        logger.warning("مخزن idempotency العنقوديّ غير متاح (رجوع محلّيّ): %s", e)
        return False, False


async def _cluster_clear(tenant_id: str, field_id: str, device: str, cmd: str) -> None:
    """يحذف مفتاح المخزن العنقوديّ (فشل الأمر ⇒ لا تمنع النافذة إعادة محاولة مشروعة). best-effort."""
    if not _pool:
        return
    key = _cluster_dedup_key(tenant_id, field_id, device, cmd)
    try:
        async with _db() as conn:
            async with conn.transaction():
                await conn.execute(
                    "SELECT set_config('app.current_tenant', $1, true)", str(tenant_id)
                )
                await conn.execute("DELETE FROM actuator_command_dedup WHERE dedup_key = $1", key)
    except Exception as e:  # noqa: BLE001 — best-effort: فشل التنظيف لا يكسر مسار الفشل/التعويض
        logger.warning("تعذّر مسح مفتاح idempotency العنقوديّ: %s", e)


# الأوامر العكسيّة المعروفة للتعويض (Saga compensation): فتح↔إغلاق، تشغيل↔إيقاف.
# إن لم يوجد عكس واضح ⇒ تُطلَب تسوية يدويّة (لا نُخمّن).
_INVERSE_COMMANDS = {
    "open": "close",
    "close": "open",
    "on": "off",
    "off": "on",
    "start": "stop",
    "stop": "start",
    # A4 جعل المفردات الكنسيّة تحرّك الصمّام فعلاً؛ بلا عكسٍ لها لا يستطيع التعويضُ إغلاقَ
    # صمّامٍ فُتح بها إن فشل أمرٌ لاحق في التسلسل (يبقى مفتوحاً حتّى المدّة أو سقف 30 دقيقة).
    "open_valve": "close_valve",
    "close_valve": "open_valve",
    "start_irrigation": "stop_irrigation",
    "stop_irrigation": "start_irrigation",
    "irrigate": "stop_irrigation",
}


def _inverse_command(command: str) -> str | None:
    """يُعيد الأمر العكسيّ المعروف (تعويض)، أو None إن لم يوجد عكس واضح."""
    return _INVERSE_COMMANDS.get(_canonical_command(command))


async def _consult_killswitch(
    tenant_id: str,
    field_id: str | None,
    valve_id: str | None,
    command: str | None = None,
    since: datetime | None = None,
) -> tuple[bool, str | None]:
    """مَفصِلُ استشارة مفتاح الطوارئ — بنفس نطاق ``evaluate_rules`` (مستأجِر+حقل+صمّام).

    مَفصِلٌ لا اختصار: ``_compensate`` تستشير **لكلّ جهاز على حدة**، وفصلُ الاستشارة
    يجعلها قابلة للقياس مستقلّةً عن حلقة التعويض. و``is_actuation_halted`` نفسها
    fail-closed، فتعذّر القاعدة يُعيد «مُوقَف» ولا يمرّ أثرٌ فيزيائيّ. An unanswered
    consultation ends with its database step (``_db``) and holds the command the same way.
    """
    if _pool is None or is_safe_direction(command):
        return await is_actuation_halted(
            None, tenant_id, field_id=field_id, valve_id=valve_id, command=command
        )
    try:
        async with _db() as ks_conn:
            return await is_actuation_halted(
                ks_conn,
                tenant_id,
                field_id=field_id,
                valve_id=valve_id,
                command=command,
                since=since,
            )
    except Exception:
        # An acquisition error is subject to the same fail-closed policy as a read error.
        return await is_actuation_halted(
            None, tenant_id, field_id=field_id, valve_id=valve_id, command=command
        )


async def _compensate(
    prior: list[dict],
    tenant_id: str,
    failed_device: str,
    failed_cmd: str,
    field_id: str | None = None,
) -> None:
    """خطّاف تعويض أوّليّ (Saga compensation hook) — ليس آلة حالات كاملة.

    عند فشل أمر ضمن تسلسل، نحاول إرسال العكس الواضح للأوامر السابقة الناجحة
    (open↔close, on↔off, start↔stop). إن لم يوجد عكس واضح ⇒ نُسجّل أنّ
    التعويض يتطلّب تدخّلاً يدويّاً (لا نُخمّن أمراً قد يكون خطيراً فيزيائيّاً).

    **ومفتاح الطوارئ يُستشار قبل كلّ إرسال** (``COMPENSATION-BYPASSES-KILLSWITCH-01``).
    والتوقيت هو ما يجعل ذلك حرجاً لا تزيّداً: التعويض يُطلَق **عند فشل أمر في منتصف
    تسلسل**، أي في اللحظة التي يرجَّح فيها أنّ المشغّل اشتبك المفتاح للتوّ — فكان
    المسار الوحيد الذي يتجاهل المفتاح هو المسار الذي يعمل **حين يُضغَط**.

    والاستشارة **لكلّ جهاز على حدة**: مفتاح صمّامٍ واحد يحجبه وحده ولا يُوقف تعويض
    البقيّة. والمحجوب يُسجَّل ``blocked`` لا ``failed`` — الحجب قرارُ سلامة، وتسميتُه
    فشلاً تُغري بإعادة المحاولة.

    حدود الصدق: هذا أوّل خطوة فقط — لا سجلّ Saga دائم، ولا إعادة محاولة،
    ولا ضمان نجاح التعويض نفسه (نُسجّل فشله إن حدث). التعويض الكامل يحتاج
    سجلّ Saga دائماً + آلة حالات + سياسة إعادة محاولة.
    """
    logger.warning(
        f"COMPENSATION: فشل الأمر '{failed_cmd}' على {failed_device} ⇒ "
        f"بدء تعويض {len(prior)} أمر/أوامر سابقة ناجحة"
    )
    # نعوّض بترتيب عكسيّ (الأحدث أوّلاً) — أقرب لإلغاء التسلسل.
    for done in reversed(prior):
        inv = _inverse_command(done["command"])
        if inv is None:
            logger.warning(
                f"COMPENSATION: لا عكس واضح للأمر '{done['command']}' على "
                f"{done['device']} ⇒ مطلوب تعويض يدويّ (manual compensation required)"
            )
            await log_command(
                rule_id=done.get("rule_id"),
                device_id=done["device"],
                command=done["command"],
                payload=done.get("payload") or {},
                status="failed",
                tenant_id=tenant_id,
            )
            continue
        # ACTUATOR-OPEN-WITHOUT-DURATION-01: عكسُ إغلاقٍ فتحٌ، وحمولةُ الإغلاق لا مدّة فيها — فتحٌ
        # تعويضيّ بلا مدّة محدودة يُرفَض قبل المفتاح والطابور والنشر، ويبقى تعويضاً يدويّاً.
        inv_wire, inv_reason = _to_firmware_wire(inv, done.get("payload") or {})
        if inv_wire is None:
            logger.warning(
                f"COMPENSATION: العكس '{inv}' على {done['device']} مرفوض ({inv_reason}) ⇒ "
                "مطلوب تعويض يدويّ (manual compensation required)"
            )
            await log_command(
                rule_id=done.get("rule_id"),
                device_id=done["device"],
                command=inv,
                payload={"refused_payload": done.get("payload") or {}, "reason": inv_reason},
                status="rejected",
                tenant_id=tenant_id,
                triggered_by="compensation",
            )
            continue
        # مفتاح إيقاف طوارئ التشغيل (fail-closed): استشِر قبل أيّ نشر MQTT — بنفس
        # نطاق `evaluate_rules` تماماً، فبوّابتان تختلفان في النطاق تختلفان في المعنى.
        # A compensating CLOSE/OFF is the safe direction: never held (ACTUATOR-KILLSWITCH-BLOCKS-CLOSE-01).
        halted, halt_reason = await _consult_killswitch(
            tenant_id, field_id, done["device"], command=inv
        )
        if halted:
            logger.warning(
                f"COMPENSATION: مفتاح إيقاف الطوارئ مُشتبَك — حجب العكس '{inv}' على "
                f"{done['device']} (حقل {field_id}): {halt_reason}"
            )
            await log_command(
                rule_id=done.get("rule_id"),
                device_id=done["device"],
                command=inv,
                payload=done.get("payload") or {},
                status="blocked",
                tenant_id=tenant_id,
            )
            continue
        logger.warning(
            f"COMPENSATION: إرسال العكس '{inv}' إلى {done['device']} (لإلغاء '{done['command']}')"
        )
        comp_id = cd.new_command_id()
        queue = await _prepare_publication(
            tenant_id=tenant_id,
            device_id=done["device"],
            command=inv,
            payload=done.get("payload") or {},
            command_id=comp_id,
            rule_id=done.get("rule_id"),
            triggered_by="compensation",
        )
        if not queue.may_publish:
            logger.error(
                "COMPENSATION blocked for %s: %s; manual intervention required",
                done["device"],
                queue.reason,
            )
            continue
        comp_ok = await send_mqtt_command(
            done["device"],
            inv,
            done.get("payload") or {},
            command_id=queue.command_id,
            tenant_id=tenant_id,
            field_id=done.get("field_id") if is_safe_direction(inv) else None,
            publish_by=queue.publish_by,
        )
        if queue.recorded:
            await log_command(
                rule_id=done.get("rule_id"),
                device_id=done["device"],
                command=inv,
                payload=done.get("payload") or {},
                status="sent" if comp_ok else "failed",
                tenant_id=tenant_id,
                command_id=comp_id,
                delivery_state=cd.state_after_publish(comp_ok, ACTUATOR_MODE),
                triggered_by="compensation",
            )
        await _close_if_overtaken(tenant_id, done["device"], inv, comp_ok, queue, field_id=field_id)
        if not comp_ok:
            logger.error(
                f"COMPENSATION: فشل أمر التعويض '{inv}' على {done['device']} ⇒ مطلوب تدخّل يدويّ"
            )


# ══════════════════════════════════════════════════════════════
# Scene Linkage Engine
# ══════════════════════════════════════════════════════════════
# A silence this many times the rule's duration ends the count. A sensor that reports every five
# minutes is never exactly on time: allowed the duration itself, "dry for five minutes" would never
# open with it. The reading may also have waited its turn behind a slow evaluation.
SILENCE_ALLOWED = 1.5


def _sustained_trigger_ready(
    key: tuple[str, str, str],
    matched: bool,
    now: float,
    duration_sec,
    store: dict[tuple[str, str, str], tuple[float, float]],
    *,
    opens: bool = True,
) -> bool:
    """دالّة نقيّة (A3): هل دام الشرط ``trigger_duration_sec`` دون قراءةٍ تنقضه؟

    قراءةٌ لا تطابق ⇒ تُصفّر النافذة. مدّة 0/فارغة ⇒ السلوك اللحظيّ السابق.

    A long silence proves nothing for an opening: two dry readings an hour apart are not five dry
    minutes. It starts the count again. A close is not held back by readings that did not come.
    """
    if not matched:
        store.pop(key, None)
        return False
    try:
        duration = float(duration_sec or 0)
    except (TypeError, ValueError):
        duration = 0.0
    if duration <= 0:
        return True
    start, last = store.get(key, (now, now))
    if opens and now - last > SILENCE_ALLOWED * duration:
        logger.warning("rule %s: no reading for %.0f s, its duration starts again", key, now - last)
        start = now
    store[key] = (start, now)
    return (now - start) >= duration


def _rule_day(row, now: datetime, zone: tzinfo = UTC) -> date | None:
    """The day of the schedule ``now`` falls in, on the rule's clock; ``None`` outside its window.

    A window that starts after it ends crosses midnight (22:00 to 06:00). Its hours after midnight
    belong to the day it opened on: for ``days_of_week``, and so that a night has one daily limit.
    When a clock is set back, one hour comes twice: only the first of the two is in the window.
    """
    local = now.astimezone(zone)
    start, end, t = row["time_window_start"], row["time_window_end"], local.time()
    if not (start and end):
        return local.date()
    if local.fold:
        return None
    if start <= end:
        return local.date() if start <= t <= end else None
    if t >= start:
        return local.date()
    return local.date() - timedelta(days=1) if t <= end else None


async def _field_clock(tenant_id: str, field_id: str) -> tuple[tzinfo | None, str]:
    """The clock of the farm ``field_id`` stands on, or why there is none. Never raises."""
    try:
        async with _db() as conn, conn.transaction():
            await _set_tenant(conn, tenant_id)
            # Nobody holds these rows long: a locked table is an unknown clock, not a wait.
            await conn.execute("SET LOCAL lock_timeout = '1s'")
            name = await conn.fetchval(
                """SELECT f.timezone FROM fields x
                   JOIN farms f ON f.farm_id = x.farm_id AND f.tenant_id = x.tenant_id
                   WHERE x.field_id = $1 AND x.tenant_id = $2::uuid""",
                field_id,
                tenant_id,
            )
    except Exception as exc:  # noqa: BLE001 - the opening is refused, with the reason
        logger.error("the farm clock of %s could not be read: %r", field_id, exc)
        return None, "farm_timezone_unreadable"
    if not name:
        return None, "farm_timezone_missing"
    zone = farm_zone(name)
    return zone, "ok" if zone else "farm_timezone_invalid"


def _reading_value(payload) -> float | None:
    """دالّة نقيّة (A3): قيمة القراءة أو ``None`` — لا تُعامَل القيمة المفقودة صفراً."""
    if not isinstance(payload, dict):
        return None
    raw = payload.get("value")
    if raw is None or isinstance(raw, bool) or not isinstance(raw, int | float | str):
        return None
    try:
        value = float(raw)
    except ValueError:
        return None
    return value if math.isfinite(value) else None


async def _registry_device(tenant_id: str, device_id: str) -> dict | None:
    """صفّ الجهاز من السجلّ السلطويّ (iot_devices) تحت RLS المستأجر. خطأ القاعدة يُرفع."""
    if _pool is None:
        raise RuntimeError("device registry unavailable")
    async with _db() as conn:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", str(tenant_id))
            row = await conn.fetchrow(
                """SELECT device_id, tenant_id::text AS tenant_id, type, field_id::text AS field_id
                   FROM iot_devices WHERE device_id=$1""",
                device_id,
            )
    record = dict(row) if row else None
    _remember_device(tenant_id, device_id, record)
    return record


def _log_mesh_rejection(tenant_id: str, device_id: str, reason: str) -> bool:
    """Log a refused mesh sample, rate-limited per (tenant, device, reason)."""
    now = _monotonic()
    key = (tenant_id, device_id, reason)
    last = _mesh_reject_logged.get(key)
    if last is not None and now - last < _MESH_REJECT_LOG_INTERVAL_S:
        return False
    if key not in _mesh_reject_logged and len(_mesh_reject_logged) >= _MESH_REJECT_LOG_MAX_KEYS:
        for stale in [
            k for k, t in _mesh_reject_logged.items() if now - t >= _MESH_REJECT_LOG_INTERVAL_S
        ]:
            del _mesh_reject_logged[stale]
        if len(_mesh_reject_logged) >= _MESH_REJECT_LOG_MAX_KEYS:
            return _note_mesh_rejection_overflow(now)
    _mesh_reject_logged[key] = now
    logger.warning(
        f"mesh telemetry rejected from device {device_id!r} (tenant {tenant_id!r}): {reason}"
    )
    return True


def _note_mesh_rejection_overflow(now: float) -> bool:
    """Count a rejection the full table cannot track; log one summary per interval."""
    _mesh_reject_overflow["suppressed"] += 1
    last = _mesh_reject_overflow["last"]
    if last is not None and now - last < _MESH_REJECT_LOG_INTERVAL_S:
        return False
    logger.warning(
        f"mesh telemetry rejections: {_mesh_reject_overflow['suppressed']} not logged individually"
        f" (throttle table full at {_MESH_REJECT_LOG_MAX_KEYS} unexpired keys)"
    )
    _mesh_reject_overflow["last"] = now
    _mesh_reject_overflow["suppressed"] = 0
    return True


def _telemetry_source_gate(
    record: dict | None, *, topic_tenant: str, topic_field: str
) -> tuple[bool, str]:
    """دالّة نقيّة (A3): الموضوع مفتاحُ بحثٍ فقط — المستأجر/الحقل يشهد بهما السجلّ."""
    if not record:
        return False, "device_not_registered"
    if str(record.get("tenant_id") or "") != str(topic_tenant):
        return False, "topic_tenant_mismatch"
    if not record.get("field_id") or str(record["field_id"]) != str(topic_field):
        return False, "topic_field_mismatch"
    return True, "ok"


def _rule_valve_gate(
    record: dict | None, *, tenant_id: str, sensor_field_id: str
) -> tuple[bool, str]:
    """دالّة نقيّة (A2): قاعدةٌ لا تُحرّك إلّا مُشغِّلاً للمستأجر **في حقل المستشعر نفسه**."""
    if not record:
        return False, "device_not_found"
    if str(record.get("tenant_id") or "") != str(tenant_id):
        return False, "device_tenant_mismatch"
    if str(record.get("type") or "").lower() != "actuator":
        return False, "device_not_actuator"
    if not record.get("field_id") or str(record["field_id"]) != str(sensor_field_id):
        return False, "device_field_mismatch"
    return True, "ok"


async def _resolve_rule_valve(
    tenant_id: str, device_id: str, sensor_field_id: str, command: str | None = None
) -> tuple[str | None, str]:
    """حقل الصمّام السلطويّ أو ``(None, reason)`` — تعذّر السجلّ ⇒ رفض (fail-closed).

    F2: إغلاقٌ لصمّامٍ قرأه السجلُّ آخرَ مرّةٍ لهذا المستأجِر وفي حقل المستشعر نفسه لا يُرفَض
    لأنّ السجلّ متعذّر الآن؛ يُحكَم بتلك القراءة (``ok_close:device_registry_error``).
    """
    try:
        record = await _registry_device(tenant_id, device_id)
    except Exception as exc:  # noqa: BLE001 — fail-closed: لا إطلاق بلا تحقّق
        logger.error("rule valve registry lookup failed for %s: %s", device_id, exc)
        cached = _cached_close_target(device_id, tenant_id) if is_safe_direction(command) else None
        if cached is not None:
            ok, _reason = _rule_valve_gate(
                {**cached, "device_id": device_id},
                tenant_id=tenant_id,
                sensor_field_id=sensor_field_id,
            )
            if ok:
                return cached["field_id"], "ok_close:device_registry_error"
        return None, "device_registry_error"
    ok, reason = _rule_valve_gate(record, tenant_id=tenant_id, sensor_field_id=sensor_field_id)
    return (str(record["field_id"]) if ok else None), reason


# F5: a refused rule consumes no cooldown, so every matching reading would write another
# `rejected` row. One row per (tenant, rule, device, reason) per window is the record; the
# refusal itself still happens on every reading.
_RULE_REJECTION_LOG_MAX_KEYS = 1024
_rule_rejection_logged: dict[tuple[str, str, str, str], float] = {}


def _rule_rejection_should_log(key: tuple[str, str, str, str], now: float, window: float) -> bool:
    """Pure over its table: record this refusal now, or was it recorded inside the window?"""
    last = _rule_rejection_logged.get(key)
    if last is not None and now - last < window:
        return False
    if (
        key not in _rule_rejection_logged
        and len(_rule_rejection_logged) >= _RULE_REJECTION_LOG_MAX_KEYS
    ):
        oldest = min(_rule_rejection_logged, key=_rule_rejection_logged.__getitem__)
        _rule_rejection_logged.pop(oldest)
    _rule_rejection_logged[key] = now
    return True


def _rule_action_payload(raw) -> dict | None:
    """نقيّ: ``automation_rules.action_payload`` (jsonb ⇒ نصّ من asyncpg، أو dict) ⇒ dict أو ``None``."""
    if raw is None:
        return {}
    if isinstance(raw, str):
        try:
            raw = json.loads(raw)
        except ValueError:
            return None
    return raw if isinstance(raw, dict) else None


class _Reading(NamedTuple):
    """One sensor reading: when it came (service clock) and the devices it closes."""

    asked_us: int
    closing: frozenset[str] = frozenset()


_SALINITY_WORD = re.compile(
    r"(soil|bulk)?ec[eaw]?(soil|water|sensor|probe|meter|value|ms)?|tds(meter|sensor)?"
    r"|cond|.*conductivit.*|sal(t|in).*"
)
_SALINITY_AR = ("ملوح", "أملاح", "املاح", "موصلي")


def _measures_salinity(sensor_type: str) -> bool:
    # The name is the installer's own: soil_ec, soilEC, SoilECSensor, EC5, ملوحة_التربة.
    name = str(sensor_type)
    words = re.sub(r"(?<=[a-z])(?=[A-Z])|(?<=[A-Z]{2})(?=[A-Z][a-z])", " ", name)
    # Whole as well as split: SALTsensor splits into "SAL Tsensor".
    return any(word in name for word in _SALINITY_AR) or any(
        _SALINITY_WORD.fullmatch(word) for word in re.split(r"[^a-z]+", f"{words} {name}".lower())
    )


async def evaluate_rules(
    sensor_type: str,
    value: float,
    tenant_id: str,
    field_id: str,
    *,
    later: Callable[[str, Callable[[], Awaitable]], None] | None = None,
    openings_of: _Reading | None = None,
):
    """Evaluate automation_rules and trigger actuators.

    ``tenant_id``/``field_id`` must be registry-attested (see ``_handle_telemetry_message``),
    never raw MQTT-topic segments.

    ``later``: the rules that open are not run here but handed to it as a second evaluation of this
    reading (``openings_of``), which reads the rules again: their cooldown and counters may have
    moved while it waited. One that waited longer than ``OPEN_PUBLISH_WINDOW_SEC`` opens nothing.
    The CLOSE rules are always run here.
    """
    if not _pool:
        return
    # حراسة per-path (A1، استعادة ما أسقطه e48c1332b): أتمتة القواعد معطّلة افتراضيّاً ⇒ لا
    # تقييم ولا إطلاق ولا تغيير حالة. ACTUATOR_MODE=real وحده لا يكفي (بوّابة مزدوجة).
    if not _automation_actuation_enabled(FEATURE_AUTOMATION_RULES_ACTUATION):
        logger.debug("أتمتة القواعد معطّلة (FEATURE_AUTOMATION_RULES_ACTUATION) — تخطّي")
        return

    reading = openings_of or _Reading(time.time_ns() // 1000)
    if openings_of and time.time_ns() // 1000 - reading.asked_us > OPEN_PUBLISH_WINDOW_SEC * 1e6:
        # Behind openings that each waited for a slow broker. The field has newer readings.
        logger.warning("a reading of %s waited too long for its turn to open valves", field_id)
        return []
    try:
        async with _db() as conn, conn.transaction():
            # AA-03: automation_rules تحت FORCE RLS — ``WHERE tenant_id`` لا يضبط السياق،
            # فبلا app.current_tenant لا يرى الدور غير المتجاوز أيّ قاعدة.
            await _set_tenant(conn, tenant_id)
            # A2: قاعدةٌ بحقلٍ تخصّ حقلها وحده؛ وقاعدةٌ بلا حقل تبقى مقيّدة بحقل الصمّام أدناه.
            rows = await conn.fetch(
                """
                SELECT rule_id, trigger_operator, trigger_threshold,
                       trigger_duration_sec, action_device, action_command,
                       action_payload, max_daily_runs, cooldown_sec,
                       last_triggered, today_run_count, last_reset_date,
                       time_window_start, time_window_end, days_of_week,
                       -- Before v338 there is no such column: every rule is on UTC then.
                       to_jsonb(r) ->> 'time_basis' AS time_basis
                FROM automation_rules r
                WHERE enabled = true
                  AND tenant_id = $1::uuid
                  AND trigger_sensor = $2
                  AND (field_id IS NULL OR field_id = $3)
                """,
                tenant_id,
                sensor_type,
                field_id,
            )

        # CLOSE rules first and side by side, each on its own: none waits for an OPEN or for
        # another rule's database steps, and none is skipped or undone because another rule failed.
        # An OPEN to a device that this same reading closes is then not sent.
        closes = [row for row in rows if is_safe_direction(row["action_command"])]
        openings = [row for row in rows if not is_safe_direction(row["action_command"])]
        if openings and _measures_salinity(sensor_type):
            # Leaching needs drainage, the water's own quality, sodium and the water balance: a
            # person decides it (owner, 2026-12-26). A rule may close on salinity, never open.
            logger.warning(
                "a salinity reading of %s opens nothing: %d rule(s) held", field_id, len(openings)
            )
            openings = []
        if openings_of is not None:
            return await _run_rules(
                openings, sensor_type, value, tenant_id, field_id, reading=reading
            )
        closed = await asyncio.gather(
            *(_run_rules([row], sensor_type, value, tenant_id, field_id) for row in closes),
            return_exceptions=True,
        )
        triggered = []
        for outcome in closed:
            if isinstance(outcome, BaseException):
                logger.error(f"evaluate_rules: a CLOSE rule failed: {outcome!r}")
            else:
                triggered.extend(outcome)
        reading = reading._replace(
            closing=frozenset(t["device"] for t in triggered if "rejected" not in t)
        )
        if later is None:
            return triggered + await _run_rules(
                openings, sensor_type, value, tenant_id, field_id, reading=reading
            )
        if openings:
            later(
                tenant_id,
                lambda: evaluate_rules(
                    sensor_type, value, tenant_id, field_id, openings_of=reading
                ),
            )
        return triggered
    except Exception as e:
        logger.error(f"evaluate_rules error: {e}")
        return []


async def _refuse_rule(row, reason: str, tenant_id: str, triggered: list[dict]) -> None:
    """Record that a rule is not sent, and why: once per window, and in the answer every time."""
    rule, device = str(row["rule_id"]), row["action_device"]
    command = _canonical_command(row["action_command"])
    logger.warning(f"قاعدة {rule}: رفض الأمر '{command}' على {device} ({reason})")
    if _rule_rejection_should_log(
        (tenant_id, rule, str(device), str(reason)),
        time.monotonic(),
        max(float(row["cooldown_sec"] or 0), ACTUATOR_DEDUP_WINDOW_SEC),
    ):
        await log_command(
            rule_id=rule,
            device_id=device,
            command=command,
            payload={"refused_payload": row["action_payload"], "reason": reason},
            status="rejected",
            tenant_id=tenant_id,
        )
    triggered.append(
        {
            "rule_id": rule,
            "device": device,
            "command": command,
            "sent": False,
            "rejected": reason,
        }
    )


async def _run_rules(
    rows,
    sensor_type: str,
    value: float,
    tenant_id: str,
    field_id: str,
    *,
    reading: _Reading | None = None,
) -> list[dict]:
    """Run ``rows`` in order as one sequence (a failure compensates the ones before it)."""
    triggered = []
    # An OPEN of this reading counts from the reading, however long it waited for its turn.
    asked_us, closing = reading or _Reading(time.time_ns() // 1000)
    try:
        now = datetime.now(UTC)
        farm_clock = None  # of the field, read for the first rule that needs it
        # أوامر هذا التقييم التي نجحت — لاستخدامها في التعويض إن فشل أمر لاحق.
        succeeded: list[dict] = []

        for row in rows:
            # Evaluate condition
            op = row["trigger_operator"]
            thresh = float(row["trigger_threshold"])
            matched = False
            if op == ">" and value > thresh:
                matched = True
            elif op == ">=" and value >= thresh:
                matched = True
            elif op == "<" and value < thresh:
                matched = True
            elif op == "<=" and value <= thresh:
                matched = True
            elif op == "==" and abs(value - thresh) < 0.001:
                matched = True

            # A3: trigger_duration_sec — الشرط يجب أن يدوم المدّة قبل الإطلاق (كان يُتجاهَل).
            # يُقيَّم قبل حواجز الجدولة كي ترى كلُّ قراءةٍ نافذةَ الاستمرار وتُصفِّرها.
            sustain_key = (tenant_id, field_id, str(row["rule_id"]))
            matched = _sustained_trigger_ready(
                sustain_key,
                matched,
                time.monotonic(),
                row["trigger_duration_sec"],
                _trigger_since,
                opens=not is_safe_direction(row["action_command"]),
            )
            if not matched:
                continue

            # Hours, days, the daily limit and the cooldown hold back an opening only: a close goes
            # out whatever they say, and without asking for a clock (ADR-0063).
            day = now.date()
            if not is_safe_direction(row["action_command"]):
                # They are the farm's. A rule from before v338 keeps the UTC it always ran on until
                # a person converts it.
                clock = UTC
                if row.get("time_basis") == "farm_local":
                    farm_clock = farm_clock or await _field_clock(tenant_id, field_id)
                    clock, reason = farm_clock
                    if clock is None:
                        await _refuse_rule(row, reason, tenant_id, triggered)
                        continue

                # Check time window and day of week
                day = _rule_day(row, now, clock)
                if day is None or day.weekday() not in (row["days_of_week"] or list(range(7))):
                    continue

                # Check daily runs
                last_reset = row["last_reset_date"]
                run_count = row["today_run_count"] or 0
                if last_reset and last_reset < day:
                    run_count = 0
                if run_count >= (row["max_daily_runs"] or 999):
                    continue

                # Check cooldown
                last_trig = row["last_triggered"]
                if last_trig and (now - last_trig).total_seconds() < (row["cooldown_sec"] or 0):
                    continue

            if matched:
                device = row["action_device"]
                cmd = _canonical_command(row["action_command"])
                # asyncpg يُعيد jsonb نصّاً (لا codec على المجمّع): بلا فكّه كان كلُّ أمر قاعدةٍ
                # يُرمى في `_to_firmware_wire` (str بلا .get) فيُسجَّل فاشلاً ويُطلِق التعويض.
                payload = _rule_action_payload(row["action_payload"])
                if payload is None and is_safe_direction(cmd):
                    payload = {}  # a CLOSE needs no payload: an unreadable one does not stop it

                # ACTUATOR-OPEN-WITHOUT-DURATION-01: أمرٌ لن يقبله السلك (فتحٌ بلا مدّة محدودة،
                # أمرٌ مجهول) يُرفَض **قبل** السجلّ السلطويّ والتكرار والمفتاح والطابور والنشر،
                # ويُسجَّل `rejected` بسببه — لا صفّ `queued` ولا تعويضٌ لأمرٍ لم يُرسَل قطّ.
                wire_cmd, wire_reason = (
                    _to_firmware_wire(cmd, payload)
                    if payload is not None
                    else (None, "invalid_action_payload")
                )
                if wire_cmd is None:
                    await _refuse_rule(row, wire_reason, tenant_id, triggered)
                    continue

                # A2: حقل الصمّام من السجلّ السلطويّ (iot_devices) — لا يُفتح صمّامٌ خارج حقل
                # المستشعر، ومفتاح الإيقاف يُستشار بحقل **الصمّام** لا بحقل موضوع MQTT.
                valve_field, valve_reason = await _resolve_rule_valve(
                    tenant_id, device, field_id, cmd
                )
                if valve_field is None:
                    logger.warning(
                        f"قاعدة {row['rule_id']}: رفض الأمر '{cmd}' على {device} ({valve_reason})"
                    )
                    if _rule_rejection_should_log(
                        (tenant_id, str(row["rule_id"]), str(device), str(valve_reason)),
                        time.monotonic(),
                        max(float(row["cooldown_sec"] or 0), ACTUATOR_DEDUP_WINDOW_SEC),
                    ):
                        await log_command(
                            rule_id=str(row["rule_id"]),
                            device_id=device,
                            command=cmd,
                            payload=payload,
                            status="rejected",
                            tenant_id=tenant_id,
                        )
                    triggered.append(
                        {
                            "rule_id": str(row["rule_id"]),
                            "device": device,
                            "command": cmd,
                            "sent": False,
                            "rejected": valve_reason,
                        }
                    )
                    continue

                # إزالة التكرار (idempotency): تخطَّ إن أُطلق نفس الأمر الفعّال
                # (tenant, field, device, command) خلال نافذة التهدئة.
                dedup_key = (tenant_id, field_id, device, cmd)
                # الإغلاق المرن: المحلّيّ يُحسَب دائماً (يبقى دافئاً للرجوع)؛ العنقوديّ حسب الوضع.
                local_fire = _dedup_should_fire(
                    dedup_key, time.monotonic(), ACTUATOR_DEDUP_WINDOW_SEC, _dedup_last_fired
                )
                if ACTUATOR_IDEMPOTENCY_MODE == "local":
                    fire = local_fire
                    cluster_fire, cluster_ok = False, False
                else:
                    cluster_fire, cluster_ok = await _cluster_should_fire(
                        tenant_id, field_id, device, cmd, ACTUATOR_DEDUP_WINDOW_SEC
                    )
                    fire, _ = decide_fire(
                        ACTUATOR_IDEMPOTENCY_MODE, local_fire, cluster_fire, cluster_ok
                    )
                    # شرط القبول 4: تعذّر المخزن في cluster ⇒ سجّل صراحةً (رجوع محلّيّ، لا crash).
                    if ACTUATOR_IDEMPOTENCY_MODE == "cluster" and not cluster_ok:
                        logger.warning(
                            "cluster_idempotency_unavailable=true — رجوع محلّيّ مؤقّت "
                            f"(حقل {field_id}، جهاز {device})"
                        )
                # المقاييس المعتمدة (الأسماء الموحّدة) — تُرصَد قبل الفرض (shadow_divergence=0 معيار الانتقال).
                for _name in idempotency_counters(
                    ACTUATOR_IDEMPOTENCY_MODE, local_fire, cluster_fire, cluster_ok, fire
                ):
                    _IDEM_METRICS[_name] = _IDEM_METRICS.get(_name, 0) + 1
                if not fire and is_safe_direction(cmd):
                    # Sent or not, it came after every OPEN asked for before it: one that still
                    # waits for its turn, or is on its way, must not have the last word.
                    _note_close(tenant_id, device, None)
                    # The same CLOSE is not repeated inside the window, unless the valve may have
                    # been opened since: then it is not the same CLOSE any more.
                    fire = await _ask_again(tenant_id, device, cmd, str(row["rule_id"]))
                    if fire:
                        _dedup_last_fired[dedup_key] = time.monotonic()
                if not fire:
                    logger.info(
                        f"إزالة تكرار ({ACTUATOR_IDEMPOTENCY_MODE}): تخطّي أمر مكرّر '{cmd}' على "
                        f"{device} (نافذة {ACTUATOR_DEDUP_WINDOW_SEC:.0f}ث، حقل {field_id})"
                    )
                    triggered.append(
                        {
                            "rule_id": str(row["rule_id"]),
                            "device": device,
                            "command": cmd,
                            "sent": False,
                            "deduped": True,
                        }
                    )
                    continue

                # مفتاح إيقاف طوارئ التشغيل (v133، fail-closed): استشِر قبل أيّ نشر MQTT.
                # مفتاح مُشتبَك مُطابِق (مستأجِر/حقل/صمّام) ⇒ لا تُرسِل الأمر — سجّله محجوباً
                # وتابِع القواعد التالية (لا نُوقف التقييم كلّه، فقد يخصّ مفتاح الحقل/الصمّام
                # هذا الأمر دون غيره). تعذّر القاعدة ⇒ مُوقَف (is_actuation_halted fail-closed).
                halted, halt_reason = await _consult_killswitch(
                    tenant_id, valve_field, device, command=cmd
                )
                if halted:
                    logger.warning(
                        f"مفتاح إيقاف الطوارئ مُشتبَك — حجب الأمر '{cmd}' على {device} "
                        f"(حقل {valve_field}): {halt_reason}"
                    )
                    _dedup_last_fired.pop(dedup_key, None)
                    if ACTUATOR_IDEMPOTENCY_MODE != "local":
                        await _cluster_clear(tenant_id, field_id, device, cmd)
                    await log_command(
                        rule_id=str(row["rule_id"]),
                        device_id=device,
                        command=cmd,
                        payload=payload,
                        status="blocked",
                        tenant_id=tenant_id,
                    )
                    triggered.append(
                        {
                            "rule_id": str(row["rule_id"]),
                            "device": device,
                            "command": cmd,
                            "sent": False,
                            "halted": True,
                            "reason": halt_reason,
                        }
                    )
                    continue

                if device in closing or (
                    # A later reading (or anyone else through this process) closed it meanwhile.
                    not is_safe_direction(cmd)
                    and await _closed_since(None, tenant_id, device, asked_us) is not None
                ):
                    _dedup_last_fired.pop(dedup_key, None)
                    if ACTUATOR_IDEMPOTENCY_MODE != "local":
                        await _cluster_clear(tenant_id, field_id, device, cmd)
                    triggered.append(
                        {
                            "rule_id": str(row["rule_id"]),
                            "device": device,
                            "command": cmd,
                            "sent": False,
                            "reason": "superseded_by_close",
                        }
                    )
                    continue

                # v238: الأمر يُسجَّل queued قبل النشر ويحمل معرّفاً يُعيده إقرار الجهاز.
                command_id = cd.new_command_id()
                queue = await _prepare_publication(
                    tenant_id=tenant_id,
                    device_id=device,
                    command=cmd,
                    payload=payload,
                    command_id=command_id,
                    rule_id=str(row["rule_id"]),
                    asked_us=asked_us,
                )
                success = False
                if queue.may_publish:
                    success = None  # an unexpected end of the publish proves nothing either way
                    try:
                        success = await send_mqtt_command(
                            device,
                            cmd,
                            payload,
                            command_id=queue.command_id,
                            tenant_id=tenant_id,
                            field_id=valve_field,
                            publish_by=queue.publish_by,
                        )
                    except Exception as send_err:
                        logger.error(f"send_mqtt_command raised for {device}: {send_err}")
                    if queue.recorded:
                        await log_command(
                            rule_id=str(row["rule_id"]),
                            device_id=device,
                            command=cmd,
                            payload=payload,
                            status="sent" if success else "failed",
                            tenant_id=tenant_id,
                            command_id=command_id,
                            delivery_state=cd.state_after_publish(success, ACTUATOR_MODE),
                        )
                    await _close_if_overtaken(
                        tenant_id, device, cmd, success, queue, field_id=valve_field
                    )

                if queue.reason in _HELD_BY_LAST_OPENING:
                    # The valve may still be open from an earlier OPEN: its duration has not elapsed
                    # (case 9), or nobody confirmed the CLOSE after it. Nothing was sent; this is
                    # not a failure to compensate for.
                    _dedup_last_fired.pop(dedup_key, None)
                    if ACTUATOR_IDEMPOTENCY_MODE != "local":
                        await _cluster_clear(tenant_id, field_id, device, cmd)
                    if queue.reason == "earlier_close_unconfirmed":
                        # This one does not end by itself: say why the field is not watered.
                        await _refuse_rule(row, queue.reason, tenant_id, triggered)
                        continue
                    triggered.append(
                        {
                            "rule_id": str(row["rule_id"]),
                            "device": device,
                            "command": cmd,
                            "sent": False,
                            "reason": queue.reason,
                        }
                    )
                    continue

                if not success:
                    # فشل أمر ضمن التسلسل ⇒ شغّل تعويض الأوامر السابقة الناجحة.
                    # نُسقط مفتاح dedup للأمر الفاشل كي لا تمنع النافذة إعادة محاولة
                    # لاحقة مشروعة (الفشل لم يُحرّك الجهاز فعليّاً).
                    _dedup_last_fired.pop(dedup_key, None)
                    if ACTUATOR_IDEMPOTENCY_MODE != "local":
                        await _cluster_clear(tenant_id, field_id, device, cmd)
                    # `field_id` يُمرَّر من المستدعي الذي يملكه — بدونه يتراجع نطاق
                    # استشارة المفتاح إلى (مستأجِر+صمّام) بصمت، فيفلت مفتاحُ الحقل.
                    await _compensate(succeeded, tenant_id, device, cmd, field_id=valve_field)
                    triggered.append(
                        {
                            "rule_id": str(row["rule_id"]),
                            "device": device,
                            "command": cmd,
                            "sent": False,
                            "reason": queue.reason
                            or (cd.OUTCOME_UNKNOWN if success is None else "publish_failed"),
                        }
                    )
                    # أوقف التسلسل بعد الفشل والتعويض (لا نُكمل أوامر تالية).
                    return triggered

                # On the list before the counters: a failure there must not hide a sent command.
                triggered.append(
                    {
                        "rule_id": str(row["rule_id"]),
                        "device": device,
                        "command": cmd,
                        "sent": success,
                        "queue_recorded": queue.recorded,
                    }
                )

                # Update rule counters
                if _pool:
                    async with _db() as conn, conn.transaction():
                        await _set_tenant(conn, tenant_id)  # AA-03: نفس سياق RLS للقراءة
                        await conn.execute(
                            """UPDATE automation_rules
                                SET last_triggered = NOW(),
                                    today_run_count = CASE
                                        WHEN last_reset_date >= $3::date THEN today_run_count + 1
                                        ELSE 1 END,
                                    last_reset_date = GREATEST(last_reset_date, $3::date)
                                WHERE rule_id = $1 AND tenant_id = $2::uuid""",
                            row["rule_id"],
                            tenant_id,
                            day,
                        )

                # استمرارٌ استُهلِك: الإطلاق التالي يتطلّب نافذةً كاملة جديدة.
                _trigger_since.pop(sustain_key, None)
                # سجّل النجاح (مع payload) كمرشّح للتعويض إن فشل أمر لاحق.
                succeeded.append(
                    {
                        "rule_id": str(row["rule_id"]),
                        "device": device,
                        "command": cmd,
                        "payload": payload,
                        "field_id": valve_field,
                    }
                )

        return triggered

    except Exception as e:
        logger.error(f"evaluate_rules error: {e}")
        return triggered


# ══════════════════════════════════════════════════════════════
# Command delivery state (v238) — queued -> published -> device_acked | device_rejected | expired
# ══════════════════════════════════════════════════════════════
# Bounded ack timeout (command_delivery.resolve_ack_timeout clamps to [5s, 3600s]).
ACTUATOR_ACK_TIMEOUT_SECONDS = cd.resolve_ack_timeout(os.getenv("ACTUATOR_ACK_TIMEOUT_SECONDS"))
# Ack retry when a fast device answers before the queued -> published write committed.
_ACK_NOT_YET_PUBLISHED_ATTEMPTS = 3
_ACK_NOT_YET_PUBLISHED_DELAY_SECONDS = 0.5


async def _set_tenant(conn, tenant_id: str) -> None:
    """RLS context for this transaction (device_commands_log is FORCE RLS, fail-closed)."""
    await conn.execute("SELECT set_config('app.current_tenant', $1, true)", str(tenant_id))


#: An OPEN is handed to the broker within this many seconds of entering the queue, or not at all
#: (``send_mqtt_command``). So a row whose outcome was never recorded has a last possible publish
#: moment, and the hold on the next OPEN is bounded. Longer than the client's own connect and
#: publish timeouts (10 s each).
OPEN_PUBLISH_WINDOW_SEC = 30.0
#: A dispatched OPEN is handed to the broker within this many seconds of asking for its claim, or not
#: at all. Another replica with the same claim may refuse the request meanwhile, and the platform
#: returns the OPEN's water 60 s after that refusal (``_RECEIPT_SETTLED_SECONDS``, ADR-0058 §10). A
#: process that froze in between must not open then. No receipt comes before the claim, so 45 leaves
#: 15 s; a slow but healthy pass (a claim of 15 s, four database steps of 5 s) fits. A CLOSE has none.
OPEN_CLAIM_MAX_AGE_SEC = 45.0
#: Canonical commands of each wire verb.
_WIRE_ALIASES = (
    [k for k, v in _FIRMWARE_WIRE_COMMANDS.items() if v == "OPEN"],
    [k for k, v in _FIRMWARE_WIRE_COMMANDS.items() if v == "CLOSE"],
)
#: An OPEN row ``o`` that may have opened the valve: any, except one known not to have.
#: ``publish_failed`` says so only with the reason this version writes: an earlier one used the same
#: state for a publish whose confirmation was lost.
_MAY_HAVE_OPENED = f"""CASE WHEN o.delivery_state IS NULL
              THEN o.status NOT IN ('rejected', 'blocked', 'failed')
              WHEN o.delivery_state = 'publish_failed'
              THEN o.delivery_reason IS DISTINCT FROM '{cd.NOT_HANDED_TO_BROKER}'
              ELSE o.delivery_state NOT IN ('simulated', 'device_rejected') END"""
#: ``t.sent_by``: the last moment the OPEN row ``o`` could have been published. ``t.seconds``: how
#: long the device then keeps the valve open.
_OPEN_TIMES = f"""(
     SELECT CASE WHEN o.published_at IS NULL AND o.delivery_state IS DISTINCT FROM 'simulated'
                 THEN o.sent_at + make_interval(secs => {OPEN_PUBLISH_WINDOW_SEC})
                 ELSE GREATEST(o.published_at, o.sent_at) END AS sent_by,
            (SELECT CASE WHEN d.seconds > 0 THEN LEAST(d.seconds, {MAX_OPEN_DURATION_SEC})
                         ELSE {MAX_OPEN_DURATION_SEC} END::double precision
               FROM (SELECT CASE WHEN jsonb_typeof(o.payload -> 'duration_sec') = 'number'
                                 THEN (o.payload ->> 'duration_sec')::numeric END AS seconds) d
            ) AS seconds) t"""
#: The device acknowledged the CLOSE row ``c`` as applied, and it came after the OPEN row ``o``.
_CLOSED_AFTER_OPEN = """c.delivery_state = 'device_acked' AND c.sent_at >= t.sent_by
          AND c.device_acked_at >= COALESCE(o.device_acked_at, '-infinity')"""
#: Is there an OPEN to this device that may still be running? (ADR-0048, addendum item 8.)
#: Unknown counts as open: every OPEN counts except one known not to have opened the valve
#: (``publish_failed``, ``simulated``, ``device_rejected``; or an untracked row that was refused).
#:   * ``sent_by``: the last moment it could have been published. Recorded: ``published_at``.
#:     Not recorded (queued, or expired from queued): the end of its publish window.
#:   * It holds until ``sent_by`` (or the device's ack, if later) plus its duration, capped at
#:     the firmware ceiling; the ceiling when the stored duration is not a positive number.
#:   * Only a CLOSE queued after ``sent_by`` that the device itself applied ends it sooner. The
#:     broker accepting a CLOSE, or no ack before its deadline, does not say the valve closed.
#: The same command id is excluded: the insert below classifies a republish of this very OPEN.
_STILL_OPEN_SQL = f"""
SELECT EXISTS (
  SELECT 1 FROM device_commands_log o
   CROSS JOIN LATERAL {_OPEN_TIMES}
   WHERE o.tenant_id = $1::uuid AND o.device_id = $2
     AND {_sql_canonical_command("o.command")} = ANY($3::text[])
     AND o.command_id IS DISTINCT FROM $5
     AND {_MAY_HAVE_OPENED}
     AND GREATEST(t.sent_by, o.device_acked_at) + make_interval(secs => t.seconds) > now()
     AND NOT EXISTS (
       SELECT 1 FROM device_commands_log c
        WHERE c.tenant_id = o.tenant_id AND c.device_id = o.device_id
          AND {_sql_canonical_command("c.command")} = ANY($4::text[])
          AND {_CLOSED_AFTER_OPEN}))
"""


#: Where the row of a dispatched CLOSE keeps the request's own time (microseconds). Written by this
#: service only, and believed only in rows the dispatch consumer wrote.
_CLOSE_TIME_FIELD = "close_requested_us"
#: Where the row of a dispatched OPEN keeps its request's own time, for the CLOSE that ends it
#: (``_end_close_ctr``). Written by this service only, and believed only in dispatch rows.
_OPEN_TIME_FIELD = "open_requested_us"
#: ``triggered_by`` of the CLOSE this service sends at the end of an opening. Nobody asked for a
#: closed valve then: it is the second half of the OPEN. So it is no answer to "did a CLOSE come
#: after this OPEN was asked for", and the two queries below leave it out.
_END_CLOSE_TRIGGERED_BY = "open_end"
#: In the row of every OPEN queued while the service ends openings. Without it the OPEN is from
#: before the feature was switched on (or from a process that has it off), however old it is.
_END_CLOSE_FIELD = "end_close"
#: The service's own fields, which do not make two commands different.
_OWN_FIELDS = f"ARRAY['{_CLOSE_TIME_FIELD}', '{_OPEN_TIME_FIELD}', '{_END_CLOSE_FIELD}']::text[]"
_ASKED_CLOSE = f"c.triggered_by IS DISTINCT FROM '{_END_CLOSE_TRIGGERED_BY}'"
#: In the payload of a person's CLOSE: they looked at the valve and it is closed. Believed only in
#: rows of the manual route, which writes who said so next to it (``_SEEN_CLOSED_BY_FIELD``).
_SEEN_CLOSED_FIELD = "valve_seen_closed"
_SEEN_CLOSED_BY_FIELD = "valve_seen_closed_by"
#: Is the device's last opening over with a CLOSE that nobody confirmed? (ADR-0048, addendum 5.)
#:   * Only the last OPEN that may have opened the valve: an acknowledged CLOSE after it answers
#:     every earlier one too.
#:   * Only if a CLOSE was due: the OPEN carries the end-CLOSE mark, or somebody sent a CLOSE after
#:     it. An opening that the device's own timer ended, with no CLOSE at all, holds nothing.
#:   * Any CLOSE after it counts as due, handed over or not, except one that this service refused;
#:     only an acknowledged one is an answer.
#:   * A person's word counts from the end of the opening on, for the valve as they saw it then.
#:   * The command id of a republish has a row, and the insert below classifies it.
#: No limit of age: time does not close a valve.
_CLOSE_UNCONFIRMED_SQL = f"""
SELECT EXISTS (
  SELECT 1 FROM (
    SELECT o.* FROM device_commands_log o
     WHERE o.tenant_id = $1::uuid AND o.device_id = $2
       AND {_sql_canonical_command("o.command")} = ANY($3::text[])
       AND {_MAY_HAVE_OPENED}
     ORDER BY o.sent_at DESC, o.command_id DESC LIMIT 1) o
   CROSS JOIN LATERAL {_OPEN_TIMES}
   WHERE ((o.payload ? '{_END_CLOSE_FIELD}') IS TRUE OR EXISTS (
       SELECT 1 FROM device_commands_log c
        WHERE c.tenant_id = o.tenant_id AND c.device_id = o.device_id
          AND {_sql_canonical_command("c.command")} = ANY($4::text[])
          AND CASE WHEN c.delivery_state IS NULL THEN c.status NOT IN ('rejected', 'blocked')
                   ELSE c.delivery_state <> 'simulated' END
          AND c.sent_at >= o.sent_at))
     AND NOT EXISTS (
       SELECT 1 FROM device_commands_log c
        WHERE c.tenant_id = o.tenant_id AND c.device_id = o.device_id
          AND {_sql_canonical_command("c.command")} = ANY($4::text[])
          AND (({_CLOSED_AFTER_OPEN})
               OR (c.triggered_by = 'manual'
                   AND c.payload -> '{_SEEN_CLOSED_FIELD}' = 'true'::jsonb
                   AND c.sent_at >= GREATEST(t.sent_by, o.device_acked_at)
                                    + make_interval(secs => t.seconds)))))
   AND NOT EXISTS (
     SELECT 1 FROM device_commands_log mine
      WHERE mine.tenant_id = $1::uuid AND mine.command_id = $5)
"""
#: An OPEN refused for one of these was held by the opening before it. Nothing was sent, and it is
#: no failure to compensate for.
_HELD_BY_LAST_OPENING = frozenset({"device_already_open", "earlier_close_unconfirmed"})
#: The time of the latest CLOSE on record for a device, whatever its origin and outcome. Without a
#: request time it is the row's own, which is later: an OPEN requested in between is refused.
_LATEST_CLOSE_SQL = f"""
SELECT max(CASE WHEN c.triggered_by = '{_DISPATCH_TRIGGERED_BY}'
                 AND jsonb_typeof(c.payload -> '{_CLOSE_TIME_FIELD}') = 'number'
                THEN (c.payload ->> '{_CLOSE_TIME_FIELD}')::numeric
                ELSE EXTRACT(EPOCH FROM c.sent_at) * 1000000 END)
  FROM device_commands_log c
 WHERE c.tenant_id = $1::uuid AND c.device_id = $2
   AND {_sql_canonical_command("c.command")} = ANY($3::text[]) AND {_ASKED_CLOSE}
"""


async def _closed_since(conn, tenant_id: str, device_id: str, requested_us: int) -> int | None:
    """The time of the latest CLOSE to this device, if it is not earlier than ``requested_us``.

    An equal time counts as a CLOSE that came after. The caller holds the tenant's transaction;
    with no connection the answer is what this process remembers.
    """
    key = (str(tenant_id).lower(), device_id)
    latest = max(_closes.get(key, -1), _closes_to_repeat.get(key, -1))
    if conn is not None:
        recorded = await conn.fetchval(_LATEST_CLOSE_SQL, tenant_id, device_id, _WIRE_ALIASES[1])
        latest = max(latest, int(recorded or -1))
    return latest if latest >= requested_us else None


#: When the latest CLOSE was recorded, and what time it is, both on the database's clock.
_LATEST_CLOSE_ROW_SQL = f"""
SELECT EXTRACT(EPOCH FROM max(c.sent_at)) * 1000000 AS closed_us,
       EXTRACT(EPOCH FROM clock_timestamp()) * 1000000 AS now_us
  FROM device_commands_log c
 WHERE c.tenant_id = $1::uuid AND c.device_id = $2
   AND {_sql_canonical_command("c.command")} = ANY($3::text[]) AND {_ASKED_CLOSE}
"""


#: ``status`` of the record of a CLOSE that repeats one just sent (``_ask_again``).
_ASKED_AGAIN = "close_asked_again"
#: May the device have been opened after the latest CLOSE that may have reached it? With no such
#: CLOSE on record nobody can tell, so the answer is yes.
_OPENED_SINCE_LAST_CLOSE_SQL = f"""
SELECT last_close.sent_at IS NULL OR EXISTS (
  SELECT 1 FROM device_commands_log o
   WHERE o.tenant_id = $1::uuid AND o.device_id = $2
     AND {_sql_canonical_command("o.command")} = ANY($3::text[])
     AND {_MAY_HAVE_OPENED}
     AND o.sent_at >= last_close.sent_at)
  FROM (SELECT max(c.sent_at) AS sent_at FROM device_commands_log c
         WHERE c.tenant_id = $1::uuid AND c.device_id = $2
           AND {_sql_canonical_command("c.command")} = ANY($4::text[])
           AND COALESCE(c.delivery_state, c.status)
               NOT IN ('publish_failed', 'device_rejected', 'rejected', 'blocked', 'failed',
                       '{_ASKED_AGAIN}')) AS last_close
"""
#: One row per device, moved to the latest time its CLOSE was asked for and found to be the same
#: as one just sent. It says when, for ``_LATEST_CLOSE_SQL``; a CLOSE that is sent after all has
#: a row of its own. If another command has that id, nothing is changed and nothing returned.
_ASK_AGAIN_SQL = f"""
INSERT INTO device_commands_log AS c
       (tenant_id, rule_id, device_id, command, payload, status, triggered_by, command_id, sent_at)
VALUES ($1::uuid, $2::uuid, $3, $4, '{{"reason": "close_asked_again_within_dedup_window"}}',
        '{_ASKED_AGAIN}', 'rule', '{_ASKED_AGAIN}_' || $3, clock_timestamp())
ON CONFLICT (tenant_id, command_id) WHERE command_id IS NOT NULL
DO UPDATE SET rule_id = EXCLUDED.rule_id, command = EXCLUDED.command,
              sent_at = clock_timestamp()
        WHERE c.status = '{_ASKED_AGAIN}'
RETURNING true
"""


async def _ask_again(tenant_id: str, device_id: str, command: str, rule_id: str) -> bool:
    """Record a CLOSE that repeats an earlier one, and say whether it must be sent all the same:
    the valve may have been opened since, or nobody can tell, or there is no record.

    The record is committed before the question is asked. An OPEN of another replica that the
    question does not see yet then sees the record when it checks after its publish.
    """
    try:
        async with _db() as conn:
            async with conn.transaction():
                await _set_tenant(conn, tenant_id)
                await conn.execute("SET LOCAL synchronous_commit = on")
                if not await conn.fetchval(_ASK_AGAIN_SQL, tenant_id, rule_id, device_id, command):
                    return True
            async with conn.transaction():
                await _set_tenant(conn, tenant_id)
                return bool(
                    await conn.fetchval(
                        _OPENED_SINCE_LAST_CLOSE_SQL, tenant_id, device_id, *_WIRE_ALIASES
                    )
                )
    except Exception as exc:  # noqa: BLE001
        logger.warning("a repeated CLOSE to %s is sent: no answer about it: %r", device_id, exc)
        return True


#: Did another OPEN take the place of the one with this command id since that CLOSE? The hold of
#: ``_STILL_OPEN_SQL`` let it through only because the first opening was over, so the CLOSE has had
#: its effect, and the later OPEN has a check of its own.
_NEWER_OPEN_SQL = f"""
SELECT EXISTS (
  SELECT 1 FROM device_commands_log o
   WHERE o.tenant_id = $1::uuid AND o.device_id = $2
     AND {_sql_canonical_command("o.command")} = ANY($3::text[])
     AND {_MAY_HAVE_OPENED}
     AND EXTRACT(EPOCH FROM o.sent_at) * 1000000 > $5
     AND o.sent_at > (SELECT mine.sent_at FROM device_commands_log mine
                       WHERE mine.tenant_id = $1::uuid AND mine.command_id = $4))
"""


async def _overtaking_close(tenant_id: str, device_id: str, queue: _Publication) -> int | None:
    """The time of the CLOSE that this published OPEN must not outlive, if there is one.

    Right at any later moment too: it compares with the time the OPEN was asked for, and a CLOSE
    that a newer OPEN followed does not count. Raises when the database gives no answer.
    """
    asked_us = queue.asked_us
    if _pool is None:
        raise ConnectionError("no database pool")
    async with _db() as conn, conn.transaction():
        await _set_tenant(conn, tenant_id)
        if queue.dispatched:
            closed_us = await _closed_since(conn, tenant_id, device_id, asked_us)
        else:
            closed_us = await _closed_since(None, tenant_id, device_id, asked_us)
            row = await conn.fetchrow(_LATEST_CLOSE_ROW_SQL, tenant_id, device_id, _WIRE_ALIASES[1])
            # How long ago this OPEN was asked for needs no common clock, only its end: the
            # answer came after the database read its clock, so the wait is never too short.
            waited_us = time.time_ns() // 1000 - asked_us
            if row["closed_us"] is not None and row["closed_us"] >= row["now_us"] - waited_us:
                closed_us = max(closed_us or 0, int(row["closed_us"]))
        if closed_us is not None and await conn.fetchval(
            _NEWER_OPEN_SQL, tenant_id, device_id, _WIRE_ALIASES[0], queue.command_id, closed_us
        ):
            return None
    return closed_us


async def _must_close(
    tenant_id: str, device_id: str, queue: _Publication, field_id: str | None
) -> tuple[int, str] | None:
    """Why this published OPEN must be closed again, with the time of that reason, or ``None``.

    A CLOSE that came while it was on its way, or a kill switch engaged by then: the switch was
    read before the row was written, and the broker's connection alone may take ten seconds.
    Raises when the database gives no answer to either question.
    """
    closed_us = await _overtaking_close(tenant_id, device_id, queue)
    if closed_us is not None:
        return closed_us, "superseded_by_close"
    halted, reason = await _consult_killswitch(tenant_id, field_id, device_id, command="open")
    if not halted:
        return None
    if reason == FAIL_CLOSED_REASON:
        raise ConnectionError("the kill switch could not be read")
    return time.time_ns() // 1000, f"killswitch:{reason}"


async def _close_if_overtaken(
    tenant_id: str,
    device_id: str,
    command: str,
    sent: bool | None,
    queue: _Publication,
    *,
    field_id: str | None = None,
) -> str | None:
    """After an OPEN was handed to the broker: close again if a CLOSE came meanwhile, or if a kill
    switch holds the valve by now. Returns the reason when it did.

    A CLOSE takes no lock and waits for nobody, so it can be recorded and sent while this OPEN
    waits for the registry, the row or the broker, and reach the device first. Its row (or this
    process's memory of it) exists before it is sent, so whoever published second sees it here.
    With no answer from the database a CLOSE of another replica cannot be seen: the check is then
    owed, and ``repeat_loop`` asks until it is answered.
    """
    if is_safe_direction(command):
        return None
    _note_publish(tenant_id, device_id, queue, sent, field_id)
    if sent is False:
        return None
    try:
        must = await _must_close(tenant_id, device_id, queue, field_id)
    except Exception as exc:  # noqa: BLE001
        logger.error("no CLOSE check yet after the OPEN to %s: %r", device_id, exc)
        closed_us = await _closed_since(None, tenant_id, device_id, queue.asked_us)
        must = None if closed_us is None else (closed_us, "superseded_by_close")
        if must is None:
            _owe_check(tenant_id, device_id, queue, field_id)
    if must is None:
        return None
    logger.warning(
        "the OPEN to %s was overtaken while being sent (%s): closing", device_id, must[1]
    )
    await _close_again(tenant_id, device_id, must[0], field_id=field_id)
    return must[1]


class _OwedCheck(NamedTuple):
    device_id: str
    queue: _Publication
    field_id: str | None
    #: ``time.monotonic()`` when the check failed, which is after the OPEN's publish.
    since: float


#: The OPENs whose check got no answer, by tenant and command id. They are few: an OPEN needs its
#: row before it is sent, so an outage leaves only those that were on their way when it began.
_checks_owed: dict[tuple[str, str], _OwedCheck] = {}
#: The device has closed the valve itself by then (its ceiling), so there is nothing left to check.
_CHECK_OWED_MAX_SEC = MAX_OPEN_DURATION_SEC


def _owe_check(tenant_id: str, device_id: str, queue: _Publication, field_id: str | None) -> None:
    key = (str(tenant_id).lower(), queue.command_id)
    _checks_owed[key] = _OwedCheck(device_id, queue, field_id, time.monotonic())
    if len(_checks_owed) > _CLOSES_MAX:
        lost = _checks_owed.pop(next(iter(_checks_owed)))
        logger.error("the OPEN to %s is not checked any more: too many are owed", lost.device_id)


async def _check_again(tenant_id: str) -> None:
    """Ask again about each OPEN of ``_checks_owed``; close it if a CLOSE or a switch overtook it.

    Only a CLOSE on record or an engaged switch closes a valve; an outage alone never does. After
    one failure no other is tried in this pass (the database is most likely down for all) and that
    one goes last.
    """
    until = time.monotonic() + _REPEAT_BUDGET_SEC
    asking = True
    for key, owed in list(_checks_owed.items()):
        if key[0] != tenant_id:
            continue
        if asking and time.monotonic() < until:
            try:
                must = await _must_close(tenant_id, owed.device_id, owed.queue, owed.field_id)
                if must is not None:
                    logger.warning(
                        "the OPEN to %s had been overtaken (%s): closing", owed.device_id, must[1]
                    )
                    await _close_again(tenant_id, owed.device_id, must[0], field_id=owed.field_id)
                _checks_owed.pop(key, None)
                continue
            except Exception as exc:  # noqa: BLE001
                logger.warning("still no CLOSE check for the OPEN to %s: %r", owed.device_id, exc)
                asking = False
                if _checks_owed.pop(key, None):
                    _checks_owed[key] = owed
        if time.monotonic() - owed.since > _CHECK_OWED_MAX_SEC and _checks_owed.pop(key, None):
            logger.error(
                "the OPEN to %s was never checked for a CLOSE (%s s): giving up",
                owed.device_id,
                _CHECK_OWED_MAX_SEC,
            )


#: How often ``repeat_loop`` looks, and how long it starts new work for one tenant and one list.
_REPEAT_INTERVAL_SEC = 5.0
_REPEAT_BUDGET_SEC = 10.0


async def _repeat_for(tenant_id: str) -> None:
    tenant = str(tenant_id).lower()
    await _check_again(tenant)
    await _repeat_closes(tenant)


async def repeat_loop() -> None:
    """Pay what is owed: the checks of ``_checks_owed``, the CLOSEs of ``_closes_to_repeat``.

    A loop of its own, not a part of the dispatch cycle: openings and CLOSEs of the manual route
    and of rules leave the same debts, for tenants no dispatch cycle runs for and with dispatch
    off, and a dispatch cycle ends early when decision-service does not answer. One thing at a
    time, so it takes at most one connection of the pool from a new CLOSE.
    """
    while True:
        await asyncio.sleep(_REPEAT_INTERVAL_SEC)
        for tenant in {key[0] for key in (*_checks_owed, *_closes_to_repeat)}:
            try:
                await _repeat_for(tenant)
            except Exception as exc:  # noqa: BLE001 — one tenant's turn does not end the loop
                logger.error("repeat loop (%s): %r", tenant, exc)


async def _repeat_closes(tenant_id: str) -> None:
    """Send once more, with a row, each CLOSE of ``_closes_to_repeat``.

    Until its row exists only this process knows of it. Another replica may have sent an older
    OPEN after it, so the row alone would not leave the valve closed. None is started after the
    budget, so that the checks get their turn; one that failed goes last.
    """
    until = time.monotonic() + _REPEAT_BUDGET_SEC
    for key, closed_us in list(_closes_to_repeat.items()):
        if key[0] != tenant_id:
            continue
        if time.monotonic() >= until:
            break
        sent = await _close_again(tenant_id, key[1], closed_us, recorded_only=True)
        too_old = time.time_ns() // 1000 - closed_us > _CLOSE_REPEAT_MAX_SEC * 1_000_000
        if sent is None and not too_old:
            break  # no row to be had: nothing was sent, and the next device would fare the same
        if not (sent or too_old or ACTUATOR_MODE == "disabled"):
            continue
        if not sent:
            logger.error("the CLOSE to %s was not sent again: giving up", key[1])
        if _closes_to_repeat.get(key) == closed_us:
            del _closes_to_repeat[key]


async def _close_again(
    tenant_id: str,
    device_id: str,
    closed_us: int,
    *,
    field_id: str | None = None,
    recorded_only: bool = False,
) -> bool | None:
    """Send a CLOSE of this service's own for one that was asked for at ``closed_us``.

    Its row carries that time, so it refuses no OPEN requested after it. ``recorded_only``: send
    nothing without a row. Returns whether it was sent; None if it has no row. In both other
    cases than True it stays in ``_closes_to_repeat``.
    """
    # Every publisher asks the kill switch; it never holds a CLOSE (``is_safe_direction``).
    halted, halt_reason = await _consult_killswitch(tenant_id, field_id, device_id, "close")
    if halted:
        logger.error("a repeated CLOSE to %s was held: %s", device_id, halt_reason)
        return None
    command_id = cd.new_command_id()
    payload = {_CLOSE_TIME_FIELD: closed_us, "reason": "close_repeated_by_service"}
    queue = await _prepare_publication(
        tenant_id=tenant_id,
        device_id=device_id,
        command="close",
        payload=payload,
        command_id=command_id,
        triggered_by=_DISPATCH_TRIGGERED_BY,
        requested_us=closed_us,
    )
    if recorded_only and not queue.recorded:
        return None
    sent = await send_mqtt_command(
        device_id,
        "close",
        payload,
        command_id=queue.command_id,
        tenant_id=tenant_id,
        field_id=field_id,
    )
    if not sent:
        logger.error("a repeated CLOSE to %s was not confirmed as sent", device_id)
        _note_close(tenant_id, device_id, closed_us, repeat=True)
    if queue.recorded:
        await log_command(
            rule_id=None,
            device_id=device_id,
            command="close",
            payload=payload,
            status="sent" if sent else "failed",
            tenant_id=tenant_id,
            command_id=command_id,
            delivery_state=cd.state_after_publish(sent, ACTUATOR_MODE),
            triggered_by=_DISPATCH_TRIGGERED_BY,
        )
    return bool(sent) if queue.recorded else None


# ── the CLOSE at the end of an opening (ADR-0048, addendum 4) ─────────────────
# The device closes the valve by its own timer. This is the second, independent stop: the service
# sends CLOSE when the opening should be over and repeats it until the device acknowledges one. An
# acknowledgement says that the device ran the relay command. It does not say where the valve is.
#
# Two loops, so that finding openings never holds up ending one. ``openings_loop`` reads them from
# ``device_commands_log``: after a restart, and those another replica sent. ``end_close_loop`` ends
# each in a task of its own at its time, with or without the database.
#: Repeat interval in the first minute, the interval after it, and how long it goes on. All three
#: count from the first try of this process, which is late if nobody was there at the end.
_END_CLOSE_RETRY_SEC = 5.0
_END_CLOSE_SLOW_RETRY_SEC = 30.0
_END_CLOSE_FAST_SEC = 60.0
_END_CLOSE_GIVE_UP_SEC = 3600.0
#: How long one closing waits for each of its two database steps before it goes on without.
_END_CLOSE_DB_WAIT_SEC = 2.0
_END_CLOSE_TICK_SEC = 0.5
_OPENINGS_INTERVAL_SEC = 5.0
#: Far enough back for every opening that still may be ended: the longest one, its publish window,
#: an ack at the last moment, and the time CLOSE is repeated.
_OPENINGS_LOOKBACK_SEC = 3.0 * 3600
#: An opening counts as unconfirmed this long after its end, and is looked for this far back.
_UNCONFIRMED_GRACE_SEC = 60.0
_UNCONFIRMED_LOOKBACK_SEC = 7.0 * 86400
_UNCONFIRMED_INTERVAL_SEC = 60.0

#: The latest OPEN of each device that may have opened its valve, when it ends, and what became of
#: it: the opening a CLOSE can still end. Only the latest: a later OPEN could enter the queue only
#: after this one was over, and has an end of its own. ``$5``: one device, or all. ``$6``: simulated openings instead of real ones.
_OPENINGS_SQL = f"""
SELECT o.command_id, o.device_id, t.seconds,
       (o.device_acked_at IS NOT NULL) AS open_acknowledged,
       GREATEST(t.sent_by, o.device_acked_at) + make_interval(secs => t.seconds) AS ends_at,
       EXTRACT(EPOCH FROM GREATEST(t.sent_by, o.device_acked_at) - clock_timestamp())
           ::double precision + t.seconds AS ends_in,
       CASE WHEN o.triggered_by = '{_DISPATCH_TRIGGERED_BY}'
             AND jsonb_typeof(o.payload -> '{_OPEN_TIME_FIELD}') = 'number'
            THEN (o.payload ->> '{_OPEN_TIME_FIELD}')::numeric
            ELSE EXTRACT(EPOCH FROM GREATEST(t.sent_by, o.device_acked_at)) * 1000000
       END::bigint AS after_us,
       (o.triggered_by = '{_DISPATCH_TRIGGERED_BY}'
        AND jsonb_typeof(o.payload -> '{_OPEN_TIME_FIELD}') = 'number') IS TRUE AS dispatched,
       (o.payload ? '{_END_CLOSE_FIELD}') IS TRUE AS marked,
       (SELECT d.field_id FROM iot_devices d
         WHERE d.tenant_id = o.tenant_id AND d.device_id = o.device_id) AS field_id,
       EXISTS (
         SELECT 1 FROM device_commands_log c
          WHERE c.tenant_id = o.tenant_id AND c.device_id = o.device_id
            AND {_sql_canonical_command("c.command")} = ANY($3::text[])
            AND CASE WHEN $6::boolean
                     THEN c.delivery_state = 'simulated' AND c.sent_at >= o.sent_at
                     ELSE {_CLOSED_AFTER_OPEN} END) AS closed,
       e.attempts, e.pending
  FROM (
    SELECT DISTINCT ON (o.device_id) o.*
      FROM device_commands_log o
     WHERE o.tenant_id = $1::uuid AND ($5::text IS NULL OR o.device_id = $5)
       AND {_sql_canonical_command("o.command")} = ANY($2::text[])
       AND o.sent_at > now() - make_interval(secs => $4::double precision)
       AND CASE WHEN $6::boolean THEN o.delivery_state = 'simulated'
                ELSE ({_MAY_HAVE_OPENED}) END
     ORDER BY o.device_id, o.sent_at DESC, o.command_id DESC) o
  CROSS JOIN LATERAL {_OPEN_TIMES}
  CROSS JOIN LATERAL (
    SELECT count(*)::int AS attempts,
           (array_agg(CASE WHEN c.ack_deadline > clock_timestamp() THEN c.delivery_state END
                      ORDER BY c.sent_at DESC, c.command_id DESC))[1] AS pending
      FROM device_commands_log c
     WHERE c.tenant_id = o.tenant_id AND c.device_id = o.device_id
       AND c.triggered_by = '{_END_CLOSE_TRIGGERED_BY}'
       AND c.payload ->> 'ends_command_id' = o.command_id) e
 WHERE o.command_id IS NOT NULL
"""


async def _read_openings(
    tenant_id: str,
    *,
    lookback: float = _OPENINGS_LOOKBACK_SEC,
    device_id: str | None = None,
    simulated: bool = False,
) -> list[dict]:
    if _pool is None:
        raise ConnectionError("no database pool")
    async with _db() as conn, conn.transaction():
        await _set_tenant(conn, tenant_id)
        rows = await conn.fetch(
            _OPENINGS_SQL, tenant_id, *_WIRE_ALIASES, lookback, device_id, simulated
        )
    return [dict(row) for row in rows]


#: Of each device, the opening that has waited longest for an acknowledged CLOSE: over for a minute
#: and followed by none. A newer OPEN is no answer to it, whether the device acknowledged that OPEN
#: or not; the CLOSE of the newer opening is one, as any later CLOSE.
#:   * ``alarm``: false only for an OPEN that carries no mark (``_END_CLOSE_FIELD``), so was not
#:     queued under this feature, that ended over an hour ago and that nobody here tried to end.
#:     The two kinds are kept apart, so that an opening of the one never hides one of the other.
#:   * ``z``: the device's last acknowledged CLOSE. No other can have come after an OPEN that this
#:     one does not follow, so each OPEN is compared with one row; only an OPEN acknowledged after
#:     that CLOSE was needs the full question.
_UNCONFIRMED_SQL = f"""
WITH last_closes AS MATERIALIZED (
  SELECT DISTINCT ON (c.device_id) c.device_id, c.sent_at, c.device_acked_at
    FROM device_commands_log c
   WHERE c.tenant_id = $1::uuid AND c.delivery_state = 'device_acked'
     AND {_sql_canonical_command("c.command")} = ANY($3::text[])
     AND c.sent_at > now() - make_interval(secs => $4::double precision)
   ORDER BY c.device_id, c.sent_at DESC
), waiting AS (
  SELECT o.command_id, o.device_id, o.tenant_id, o.sent_at,
         (o.device_acked_at IS NOT NULL) AS open_acknowledged,
         GREATEST(t.sent_by, o.device_acked_at) + make_interval(secs => t.seconds) AS ends_at,
         (o.payload ? '{_END_CLOSE_FIELD}') IS TRUE AS marked
    FROM device_commands_log o
   CROSS JOIN LATERAL {_OPEN_TIMES}
    LEFT JOIN last_closes z ON z.device_id = o.device_id
   WHERE o.tenant_id = $1::uuid AND o.command_id IS NOT NULL
     AND {_sql_canonical_command("o.command")} = ANY($2::text[])
     AND o.sent_at > now() - make_interval(secs => $4::double precision)
     AND ({_MAY_HAVE_OPENED})
     AND CASE WHEN z.sent_at IS NULL OR z.sent_at < t.sent_by THEN true
              WHEN o.device_acked_at IS NULL OR z.device_acked_at >= o.device_acked_at THEN false
              ELSE NOT EXISTS (
                SELECT 1 FROM device_commands_log c
                 WHERE c.tenant_id = o.tenant_id AND c.device_id = o.device_id
                   AND {_sql_canonical_command("c.command")} = ANY($3::text[])
                   AND {_CLOSED_AFTER_OPEN}) END
), judged AS (
  SELECT w.*, (w.marked
               OR w.ends_at > clock_timestamp() - interval '1 hour'
               OR w.command_id IN (
                 SELECT c.payload ->> 'ends_command_id' FROM device_commands_log c
                  WHERE c.tenant_id = $1::uuid AND c.triggered_by = '{_END_CLOSE_TRIGGERED_BY}'
                    AND c.sent_at > now() - make_interval(secs => $4::double precision)
                    AND c.payload ->> 'ends_command_id' IS NOT NULL)) AS alarm
    FROM waiting w
   WHERE w.ends_at < clock_timestamp() - make_interval(secs => $5::double precision)
), longest AS MATERIALIZED (
  SELECT DISTINCT ON (j.device_id, j.alarm) j.*
    FROM judged j
   ORDER BY j.device_id, j.alarm, j.sent_at, j.command_id
)
SELECT l.command_id, l.device_id, l.open_acknowledged, l.ends_at, l.alarm,
       (SELECT count(*)::int FROM device_commands_log c
         WHERE c.tenant_id = l.tenant_id AND c.device_id = l.device_id
           AND c.triggered_by = '{_END_CLOSE_TRIGGERED_BY}'
           AND c.payload ->> 'ends_command_id' = l.command_id) AS attempts,
       (SELECT d.field_id FROM iot_devices d
         WHERE d.tenant_id = l.tenant_id AND d.device_id = l.device_id) AS field_id
  FROM longest l
 ORDER BY l.device_id, l.alarm
"""


async def _read_unconfirmed(tenant_id: str) -> list[dict]:
    if _pool is None:
        raise ConnectionError("no database pool")
    async with _db() as conn, conn.transaction():
        await _set_tenant(conn, tenant_id)
        rows = await conn.fetch(
            _UNCONFIRMED_SQL,
            tenant_id,
            *_WIRE_ALIASES,
            _UNCONFIRMED_LOOKBACK_SEC,
            _UNCONFIRMED_GRACE_SEC,
        )
    return [dict(row) for row in rows]


class _Opening:
    """One OPEN whose end this process looks after. Times are on the event loop's clock."""

    def __init__(
        self,
        *,
        tenant_id: str,
        device_id: str,
        command_id: str,
        seconds: float,
        ends: float = 0.0,
        after_us: int = 0,
        dispatched: bool = False,
    ) -> None:
        self.tenant_id = tenant_id
        self.device_id = device_id
        self.command_id = command_id
        self.field_id: str | None = None
        self.seconds = seconds
        self.ends = ends
        #: The OPEN's place among the device's commands, in microseconds (``_end_close_ctr``).
        self.after_us = after_us
        #: ``after_us`` is the request time of a dispatched OPEN, not the time of its publish.
        self.dispatched = dispatched
        #: When this process first tried to end it, how many CLOSEs it handed over, and whether the
        #: database answered at the last one.
        self.first_try: float | None = None
        self.handed_over = 0
        self.checked = False
        #: Which CLOSE row of this opening is in use, from 1, and its state (None: not written).
        self.number = 1
        self.row_state: str | None = None
        #: The device refused this CLOSE: it has run a command numbered higher.
        self.refused = False
        self.next_try = 0.0
        self.task: asyncio.Task | None = None

    def tried_for(self, now: float) -> float:
        """Seconds since the end, or since the first try if that came later."""
        return now - max(self.ends, now if self.first_try is None else self.first_try)


_openings: dict[tuple[str, str], _Opening] = {}
#: Tenants whose OPEN this process sent. They are looked after even if nobody listed them.
_end_close_served: set[str] = set()
#: The openings that raise the alarm, by tenant and command id, as last read (``_UNCONFIRMED_SQL``).
_unconfirmed: dict[str, dict[str, dict]] = {}
#: Openings whose CLOSE this process stopped repeating, until their device confirms one.
_given_up: dict[tuple[str, str], _Opening] = {}
_END_CLOSE_METRICS = {"sent": 0, "unsent": 0, "given_up": 0}
_openings_read_at: dict[str, float] = {}


def _end_close_on() -> bool:
    return _end_close_enabled(FEATURE_ACTUATOR_END_CLOSE) and ACTUATOR_MODE != "disabled"


def _end_close_listed() -> set[str]:
    listed = (
        *_dispatch_tenants(ACTUATOR_END_CLOSE_TENANT_IDS),
        *_dispatch_tenants(ACTUATOR_DISPATCH_TENANT_IDS),
    )
    return {tenant.lower() for tenant in listed}


def _end_close_id(opening: _Opening) -> str:
    """The same on every replica and after a restart, so their CLOSEs share one row."""
    name = json.dumps([opening.tenant_id, opening.command_id])
    return f"end_{hashlib.sha256(name.encode()).hexdigest()[:32]}_{opening.number}"


def _end_close_ctr(opening: _Opening) -> int:
    """Right after its OPEN and before any command asked for later, one higher for each CLOSE sent.

    The device runs a command only if its counter is above the last one it ran. A live counter
    would make it refuse an OPEN that was requested before this moment and is sent after it, and a
    CLOSE that arrives late would end that newer opening. Another OPEN requested in the same
    millisecond differs only in the slot below it (``stable_counter``), so the CLOSE takes the slots
    next to its own OPEN's.
    """
    own = None
    if opening.dispatched:
        asked = datetime(1970, 1, 1, tzinfo=UTC) + timedelta(microseconds=opening.after_us)
        own = cs.stable_counter(asked.isoformat(), opening.command_id)
    if own is None:  # a live counter, taken before ``after_us``
        own = (opening.after_us // 1000 + 1) * cs.CTR_SUB_RANGE
    return own + 1 + opening.handed_over


def _note_opening(
    tenant_id: str,
    device_id: str,
    command_id: str,
    payload: dict | None,
    publish_by: float,
    asked_us: int,
    dispatched: bool,
) -> None:
    """An OPEN has its row and is about to be sent. Until more is known it ends as late as it can."""
    if not _end_close_on():
        return
    tenant = str(tenant_id).lower()
    if tenant not in _end_close_served:
        _end_close_served.add(tenant)
        if tenant not in _end_close_listed():
            logger.warning(
                "tenant %s is not in ACTUATOR_END_CLOSE_TENANT_IDS: after a restart its openings "
                "get no CLOSE from this service",
                tenant,
            )
    seconds = float((payload or {}).get("duration_sec") or MAX_OPEN_DURATION_SEC)
    _openings[tenant, command_id] = _Opening(
        tenant_id=tenant,
        device_id=device_id,
        command_id=command_id,
        seconds=seconds,
        ends=publish_by + seconds,
        after_us=asked_us if dispatched else time.time_ns() // 1000,
        dispatched=dispatched,
    )


def _note_publish(
    tenant_id: str, device_id: str, queue: _Publication, sent: bool | None, field_id: str | None
) -> None:
    """The publish of a noted OPEN ended: it went out now, may have gone out, or did not."""
    tenant = str(tenant_id).lower()
    opening = _openings.get((tenant, queue.command_id))
    if opening is None:
        return
    if sent is False:
        del _openings[tenant, queue.command_id]
        return
    opening.field_id = field_id
    if sent:
        opening.ends = asyncio.get_running_loop().time() + opening.seconds
        if not queue.dispatched:
            opening.after_us = time.time_ns() // 1000
    for key, other in list(_openings.items()):
        if other is not opening and (key[0], other.device_id) == (tenant, device_id):
            del _openings[key]


def _note_open_acked(tenant_id: str, command_id: str) -> None:
    opening = _openings.get((str(tenant_id).lower(), command_id))
    if opening is not None:
        opening.ends = asyncio.get_running_loop().time() + opening.seconds


def _note_end_close_refused(tenant_id: str, command_id: str) -> None:
    for (tenant, _), opening in _openings.items():
        if tenant == str(tenant_id).lower() and _end_close_id(opening) == command_id:
            opening.refused = True


def _learn(opening: _Opening, row: dict) -> None:
    """Take over what the database knows of an opening."""
    opening.ends = asyncio.get_running_loop().time() + row["ends_in"]
    opening.after_us = row["after_us"]
    opening.dispatched = row["dispatched"]
    opening.field_id = row["field_id"] or opening.field_id
    # A row that can still be acknowledged is used again; otherwise the next CLOSE gets a new one.
    pending = row["pending"] if row["pending"] in (cd.QUEUED, cd.PUBLISHED) else None
    opening.number = row["attempts"] + (0 if pending else 1)
    opening.row_state = pending


async def _end_opening(opening: _Opening) -> None:
    """Send the CLOSE of one opening that is over, once. ``end_close_loop`` repeats it."""
    loop = asyncio.get_running_loop()
    key = (opening.tenant_id, opening.command_id)
    simulated = ACTUATOR_MODE != "real"
    try:
        async with asyncio.timeout(_END_CLOSE_DB_WAIT_SEC):
            rows = await _read_openings(
                opening.tenant_id,
                # As far back as ``openings_loop`` finds an opening that nobody ended.
                lookback=_UNCONFIRMED_LOOKBACK_SEC,
                device_id=opening.device_id,
                simulated=simulated,
            )
        known = True
    except Exception as exc:  # noqa: BLE001 — a closed valve does not wait for the database
        logger.warning("the end CLOSE to %s goes out unchecked: %r", opening.device_id, exc)
        known = False
    opening.checked = known
    if known:
        row = rows[0] if rows else None
        if row is None or row["command_id"] != opening.command_id or row["closed"]:
            # Closed already, never opened after all, or followed by another OPEN.
            if _openings.get(key) is opening:
                del _openings[key]
            return
        _learn(opening, row)
        if opening.ends > loop.time():
            return
    if opening.first_try is None:
        opening.first_try = loop.time()
    fast = opening.tried_for(loop.time()) < _END_CLOSE_FAST_SEC
    opening.next_try = loop.time() + (_END_CLOSE_RETRY_SEC if fast else _END_CLOSE_SLOW_RETRY_SEC)
    # Every publisher asks the kill switch; it never holds a CLOSE (``is_safe_direction``).
    halted, halt_reason = await _consult_killswitch(
        opening.tenant_id, opening.field_id, opening.device_id, "close"
    )
    if halted:
        logger.error("the end CLOSE to %s was held: %s", opening.device_id, halt_reason)
        return
    command_id = _end_close_id(opening)
    payload = {"reason": "end_of_opening", "ends_command_id": opening.command_id}
    if known and opening.row_state is None:
        try:
            async with asyncio.timeout(_END_CLOSE_DB_WAIT_SEC):
                if await record_command_queued(
                    tenant_id=opening.tenant_id,
                    device_id=opening.device_id,
                    command="close",
                    payload=payload,
                    command_id=command_id,
                    triggered_by=_END_CLOSE_TRIGGERED_BY,
                ):
                    opening.row_state = cd.QUEUED
        except _ExistingCommand:
            pass  # another replica wrote it a moment ago and records its publish itself
        except TimeoutError:
            logger.warning("the end CLOSE to %s goes out without a row", opening.device_id)
    sent = await send_mqtt_command(
        opening.device_id,
        "close",
        payload,
        command_id=command_id,
        tenant_id=opening.tenant_id,
        field_id=opening.field_id,
        # Refused by the device, or nothing after a minute: it may have run a command numbered
        # higher. Then the CLOSE goes above everything, if the database says it is still wanted.
        close_ctr=None if known and (opening.refused or not fast) else _end_close_ctr(opening),
    )
    if sent is not False:
        opening.handed_over += 1
    _END_CLOSE_METRICS["unsent" if sent is False else "sent"] += 1
    logger.info(
        "end CLOSE %s to %s for the opening %s: %s",
        command_id,
        opening.device_id,
        opening.command_id,
        {True: "sent", None: "sent, no broker confirmation", False: "not sent"}[sent],
    )
    # Not sent: the row stays queued for the next try instead of ending as `publish_failed`.
    if opening.row_state == cd.QUEUED and sent is not False:
        await log_command(
            rule_id=None,
            device_id=opening.device_id,
            command="close",
            payload=payload,
            status="sent" if sent else "failed",
            tenant_id=opening.tenant_id,
            command_id=command_id,
            delivery_state=cd.state_after_publish(sent, ACTUATOR_MODE),
            triggered_by=_END_CLOSE_TRIGGERED_BY,
        )


async def _end_opening_logged(opening: _Opening) -> None:
    try:
        await _end_opening(opening)
    except Exception as exc:  # noqa: BLE001
        logger.error("the end CLOSE to %s failed: %r", opening.device_id, exc)
        opening.next_try = asyncio.get_running_loop().time() + _END_CLOSE_RETRY_SEC


def _end_due_openings() -> None:
    """Start a task for each opening that is over and whose CLOSE is due (again)."""
    now = asyncio.get_running_loop().time()
    for key, opening in list(_openings.items()):
        if now < opening.ends or now < opening.next_try:
            continue
        if opening.task is not None and not opening.task.done():
            continue
        if opening.tried_for(now) > _END_CLOSE_GIVE_UP_SEC:
            del _openings[key]
            _given_up[key] = opening
            _END_CLOSE_METRICS["given_up"] += 1
            logger.error(
                "no acknowledged CLOSE for the opening %s of %s after %s s: no longer repeated. "
                "Check the valve on site",
                opening.command_id,
                opening.device_id,
                int(_END_CLOSE_GIVE_UP_SEC),
            )
            continue
        opening.task = asyncio.create_task(_end_opening_logged(opening))


async def end_close_loop() -> None:
    """End openings on time. It waits for nothing: neither the database nor another device."""
    while True:
        try:
            _end_due_openings()
        except Exception as exc:  # noqa: BLE001
            logger.error("end CLOSE loop: %r", exc)
        await asyncio.sleep(_END_CLOSE_TICK_SEC)


async def _find_openings(tenant_id: str, lookback: float = _OPENINGS_LOOKBACK_SEC) -> None:
    """Take over the openings on record: from before a restart, or sent by another replica.

    One that ended long ago too, if nobody was there to end it: a late CLOSE cannot harm a newer
    opening on a v2 device (``_end_close_ctr``), and there was none on record a moment before it is
    sent. An OPEN from before the feature is ended only in the hour after its end.
    """
    simulated = ACTUATOR_MODE != "real"
    for row in await _read_openings(tenant_id, lookback=lookback, simulated=simulated):
        key = (tenant_id, row["command_id"])
        if row["closed"]:
            _openings.pop(key, None)
            continue
        if not (row["marked"] or row["ends_in"] > -_END_CLOSE_GIVE_UP_SEC):
            continue
        if key in _given_up:
            if _given_up[key].checked:
                continue
            # Given up without an answer from the database, so no acknowledgement could be kept.
            del _given_up[key]
        opening = _openings.get(key)
        if opening is None:
            opening = _openings[key] = _Opening(
                tenant_id=tenant_id,
                device_id=row["device_id"],
                command_id=row["command_id"],
                seconds=row["seconds"],
            )
        if opening.task is None or opening.task.done():
            _learn(opening, row)


async def _find_unconfirmed(tenant_id: str) -> None:
    """Refresh the openings that the metric and the alert are about, and say what is new."""
    before = _unconfirmed.get(tenant_id, {})
    found = {row["command_id"]: row for row in await _read_unconfirmed(tenant_id) if row["alarm"]}
    _unconfirmed[tenant_id] = found
    waiting = {row["device_id"] for row in found.values()}
    for key, opening in list(_given_up.items()):
        if key[0] == tenant_id and opening.device_id not in waiting:
            del _given_up[key]
    for command_id in found.keys() - before.keys():
        logger.error(
            "UNCONFIRMED CLOSE tenant=%s device=%s opening=%s: it should have ended at %s and no "
            "CLOSE was acknowledged by the device since (%s recorded). Whether the valve is closed "
            "is not known",
            tenant_id,
            found[command_id]["device_id"],
            command_id,
            found[command_id]["ends_at"].isoformat(),
            found[command_id]["attempts"],
        )
    for command_id in before.keys() - found.keys():
        if before[command_id]["ends_at"] < datetime.now(UTC) - timedelta(
            seconds=_UNCONFIRMED_LOOKBACK_SEC - MAX_OPEN_DURATION_SEC
        ):
            logger.error(
                "tenant=%s opening=%s is not looked at any more: too long ago. No CLOSE was "
                "acknowledged since",
                tenant_id,
                command_id,
            )
        else:
            logger.info(
                "tenant=%s opening=%s is not an unconfirmed CLOSE any more", tenant_id, command_id
            )


async def openings_loop() -> None:
    """Read the openings of every known tenant, and now and then the unconfirmed ones."""
    checked: dict[str, float] = {}
    if not _end_close_listed():
        logger.warning("end CLOSE is on but no tenant is listed: restarts are not covered")
    while True:
        for tenant in sorted(_end_close_listed() | _end_close_served):
            try:
                now = asyncio.get_running_loop().time()
                if now - checked.get(tenant, -_UNCONFIRMED_INTERVAL_SEC) >= (
                    _UNCONFIRMED_INTERVAL_SEC
                ):
                    await _find_openings(tenant, _UNCONFIRMED_LOOKBACK_SEC)
                    await _find_unconfirmed(tenant)
                    checked[tenant] = now
                else:
                    await _find_openings(tenant)
                now = asyncio.get_running_loop().time()
                _openings_read_at[tenant] = now
            except Exception as exc:  # noqa: BLE001 — one tenant's turn does not end the loop
                logger.error("openings of tenant %s were not read: %r", tenant, exc)
                _openings_read_at.setdefault(tenant, asyncio.get_running_loop().time())
        await asyncio.sleep(_OPENINGS_INTERVAL_SEC)


def _unconfirmed_count(now: float) -> int | None:
    """Valves to look at: those on record, and those this process knows of while the database is
    silent. ``None`` when there are none but not every tenant has been read yet: after a restart a
    zero would clear the alert of the process before."""
    if not _end_close_on():
        return 0
    valves = {(t, row["device_id"]) for t, found in _unconfirmed.items() for row in found.values()}
    valves |= {(key[0], opening.device_id) for key, opening in _given_up.items()}
    valves |= {
        (key[0], opening.device_id)
        for key, opening in _openings.items()
        if now - opening.ends > _UNCONFIRMED_GRACE_SEC
    }
    if not valves and not (_end_close_listed() | _end_close_served) <= _unconfirmed.keys():
        return None
    return len(valves)


def end_close_metrics_text() -> str:
    """Prometheus text (routers/metrics.py). No tenant or device labels."""
    now = asyncio.get_running_loop().time()
    age = max((now - at for at in _openings_read_at.values()), default=0.0)
    values = (
        ("end_close_enabled", "gauge", "1 if this service ends openings.", int(_end_close_on())),
        (
            "unconfirmed_closes",
            "gauge",
            "Valves with an opening past its end and no acknowledged CLOSE since. Absent until "
            "the openings have been read.",
            _unconfirmed_count(now),
        ),
        (
            "openings_read_age_seconds",
            "gauge",
            "Age of the oldest tenant's last successful look at its openings.",
            round(age, 1),
        ),
        ("end_closes_sent_total", "counter", "End CLOSEs handed over.", _END_CLOSE_METRICS["sent"]),
        (
            "end_closes_unsent_total",
            "counter",
            "End CLOSEs that did not reach the broker (repeated).",
            _END_CLOSE_METRICS["unsent"],
        ),
        (
            "end_closes_given_up_total",
            "counter",
            "Openings whose CLOSE is no longer repeated.",
            _END_CLOSE_METRICS["given_up"],
        ),
    )
    lines = []
    for name, kind, text, value in values:
        if value is None:
            continue
        full = f"sahool_actuator_{name}"
        lines += [f"# HELP {full} {text}", f"# TYPE {full} {kind}", f"{full} {value}"]
    return "\n".join(lines) + "\n"


class _ExistingCommand(Exception):
    """An occupied ID and the outcome of comparing its durable identity."""


class _Publication(NamedTuple):
    command_id: str
    may_publish: bool
    recorded: bool
    reason: str | None
    #: Event-loop time after which an OPEN must not be handed to the broker any more.
    publish_by: float | None = None
    #: When the command was asked for, in microseconds: on decision-service's clock if it was
    #: ``dispatched``, else on this service's (``_close_if_overtaken``).
    asked_us: int = 0
    dispatched: bool = False


#: What the row under a CLOSE's id can say without the CLOSE having been sent. ``expired`` covers a
#: crash after the row was queued; both of these states are final, so the row cannot be used again.
_CLOSE_SENT_AGAIN = frozenset(
    {"command_id_conflict", "existing_expired", "existing_publish_failed"}
)
#: Nor does this one, once the service is out of simulation: nothing was on the wire. While it is
#: still in simulation the CLOSE is as handled as it can be there.
_CLOSE_ONLY_SIMULATED = "existing_simulated"


async def _prepare_publication(
    *,
    tenant_id: str,
    device_id: str,
    command: str,
    payload: dict,
    command_id: str,
    rule_id: str | None = None,
    triggered_by: str = "rule",
    requested_us: int | None = None,
    asked_us: int | None = None,
    window_end: float | None = None,
    claim_end: float | None = None,
    existing_only: bool = False,
) -> _Publication | None:
    """Record a command as queued and say whether it may be published.

    ``window_end`` (event-loop clock): the end of the approved plan's window. An OPEN whose duration
    does not fit before it is refused, and one that no longer fits when the broker takes it is not
    handed over. ``claim_end`` (same clock): the same for the claim of a dispatched OPEN
    (``OPEN_CLAIM_MAX_AGE_SEC``).

    ``requested_us`` is the request time of a dispatched command (``_requested_us``). An OPEN
    with one is refused when a CLOSE to its device came at or after it. Any other OPEN is asked
    for just now, or at ``asked_us`` (service clock); a CLOSE that comes while it is on its way is
    found after its publish (``_close_if_overtaken``).
    """
    closing = is_safe_direction(command) and _to_firmware_wire(command, payload)[0] == "CLOSE"
    if closing:
        _note_close(tenant_id, device_id, requested_us)
    # The signer strips the wire ID. Two SQL keys must never identify one wire
    # command. Reserve the separate emergency correlation namespace for stops.
    if not command_id or command_id != command_id.strip() or command_id.startswith("safestop_v1_"):
        return _Publication(command_id, False, False, "invalid_command_id")
    if existing_only:
        # Never reserve an opening on this read. Without a trusted record we must
        # still pass the ordinary insert-and-hold gate before anything reaches MQTT.
        try:
            async with _db() as conn, conn.transaction():
                await _set_tenant(conn, tenant_id)
                normalized, _ = _json_fields(payload)
                reason = await _existing_command_reason(
                    conn,
                    tenant_id,
                    command_id,
                    device_id,
                    _canonical_command(command),
                    normalized,
                    rule_id,
                    triggered_by,
                )
        except Exception as exc:
            raise ConnectionError("existing dispatch evidence unavailable") from exc
        return _Publication(command_id, False, False, reason) if reason else None
    has_row = False
    # Taken before the row exists, so the row's own `sent_at` is never earlier than this.
    publish_by = asyncio.get_running_loop().time() + OPEN_PUBLISH_WINDOW_SEC
    start_by = None  # the last moment an OPEN still fits in its plan's window
    if window_end is not None and not closing:
        start_by = window_end - float((payload or {}).get("duration_sec") or MAX_OPEN_DURATION_SEC)
        publish_by = min(publish_by, start_by)
    if claim_end is not None and not closing:
        publish_by = min(publish_by, claim_end)
    dispatched = requested_us is not None
    asked_us = requested_us if dispatched else asked_us or time.time_ns() // 1000
    try:
        # One database step (``_db``) bounds pool acquisition, statements and commit, including
        # on a shutdown command. Cancellation of the caller must still stop publication.
        recorded = await record_command_queued(
            tenant_id=tenant_id,
            device_id=device_id,
            command=command,
            payload=payload,
            command_id=command_id,
            rule_id=rule_id,
            triggered_by=triggered_by,
            requested_us=requested_us,
            start_by=start_by,
            claim_end=claim_end,
        )
    except _ExistingCommand as existing:
        if closing and str(existing) == "existing_queued":
            # A crash may have left this verified stop queued before it reached the wire.
            return _Publication(command_id, True, True, "retry_queued_close")
        again = str(existing) in _CLOSE_SENT_AGAIN or (
            str(existing) == _CLOSE_ONLY_SIMULATED and ACTUATOR_MODE == "real"
        )
        if not (closing and again):
            return _Publication(command_id, False, False, str(existing))
        # The id belongs to another command, or its row ended without a confirmed publish. That
        # is no reason to keep a valve open: this stop goes out under its own wire id, below.
        recorded, has_row = False, str(existing) != "command_id_conflict"
    except Exception as exc:
        logger.warning("Queue confirmation unavailable for %s (%s)", command_id, type(exc).__name__)
        recorded = False
    if recorded is True:
        if not closing:
            _note_opening(
                tenant_id, device_id, command_id, payload, publish_by, asked_us, dispatched
            )
        return _Publication(command_id, True, True, None, publish_by, asked_us, dispatched)
    if closing:
        if not has_row:
            _note_close(tenant_id, device_id, requested_us, repeat=True)
        # An uncertain write might hide a different command under the supplied ID.
        # A separate wire ID keeps this stop's ACK away from that row.
        # A governed retry uses the same separate, secret-bound wire ID. Other paths
        # already allocate a new random command ID for each request.
        wire_id = "safestop_v1_" + cd.new_command_id().removeprefix("cmd_")
        if triggered_by == _DISPATCH_TRIGGERED_BY:
            token = _delivery_token(
                tenant_id, json.dumps(["emergency_close", device_id, command_id])
            )
            if token:
                wire_id = "safestop_v1_" + token[:32]
        logger.warning(
            "Emergency CLOSE without queue confirmation: tenant=%s device=%s requested_id=%s wire_id=%s",
            tenant_id,
            device_id,
            command_id,
            wire_id,
        )
        return _Publication(wire_id, True, False, "emergency_close_without_queue")
    logger.error(
        "Physical command blocked: queue unavailable tenant=%s device=%s id=%s",
        tenant_id,
        device_id,
        command_id,
    )
    return _Publication(command_id, False, False, "command_queue_unavailable")


async def _existing_command_reason(
    conn,
    tenant_id: str,
    command_id: str,
    device_id: str,
    command: str,
    payload: dict,
    rule_id: str | None,
    triggered_by: str,
) -> str | None:
    """Compare durable identity before reusing a row as delivery evidence."""
    row = await conn.fetchrow(
        f"""SELECT delivery_state, ack_deadline,
             (device_id = $3
              AND payload - {_OWN_FIELDS} = $5::jsonb - {_OWN_FIELDS}
              AND {_sql_canonical_command("command")} = $4
              AND rule_id IS NOT DISTINCT FROM $6::uuid
              AND triggered_by IS NOT DISTINCT FROM $7::text
              AND mqtt_topic = $8) AS matches
        FROM device_commands_log
       WHERE tenant_id = $1::uuid AND command_id = $2""",
        tenant_id,
        command_id,
        device_id,
        command,
        json.dumps(payload),
        rule_id,
        triggered_by,
        f"sahool/actuator/{device_id}/command",
    )
    if row is None:
        return None
    if not row["matches"]:
        return "command_id_conflict"
    return f"existing_{cd.effective_state(dict(row), datetime.now(UTC))}"


async def record_command_queued(
    *,
    tenant_id: str,
    device_id: str,
    command: str,
    payload: dict,
    command_id: str,
    rule_id: str | None = None,
    triggered_by: str = "rule",
    requested_us: int | None = None,
    start_by: float | None = None,
    claim_end: float | None = None,
) -> bool:
    """Only a newly committed insert grants publication. Classify occupied IDs under RLS."""
    if not _pool:
        return False
    now = datetime.now(UTC)
    command = _canonical_command(command)
    payload, dropped = _json_fields(payload)
    if dropped:
        logger.warning("%s: fields JSON cannot carry were dropped: %s", command_id, dropped)
    if _end_close_on() and _to_firmware_wire(command, payload)[0] == "OPEN":
        payload = {**payload, _END_CLOSE_FIELD: True}
    try:
        async with _db() as conn:
            # READ COMMITTED whatever the server's default is: the check below must see an OPEN
            # committed while it waited for the lock. A snapshot taken before the wait would not.
            async with conn.transaction(isolation="read_committed"):
                await _set_tenant(conn, tenant_id)
                await conn.execute("SET LOCAL synchronous_commit = on")
                if _to_firmware_wire(command, payload)[0] == "OPEN":
                    # Case 9 (ADR-0048): the firmware lets a second OPEN replace the running
                    # duration without restarting the open timer, so it could extend an
                    # opening. Refuse an OPEN while the last one may still be running. The lock
                    # makes the check and the insert below one step per device; it ends with this
                    # transaction, before the publish. From there the committed `queued` row
                    # itself holds the next OPEN. A CLOSE never takes the lock.
                    await conn.execute(
                        "SELECT pg_advisory_xact_lock(hashtextextended("
                        "'actuator-open|' || $1::uuid::text || '|' || $2::text, 0))",
                        tenant_id,
                        device_id,
                    )
                    refusal, at = None, asyncio.get_running_loop().time()
                    if claim_end is not None and at >= claim_end:
                        refusal = "claim_too_old"
                    elif start_by is not None and at > start_by:
                        refusal = "duration_exceeds_plan_window"
                    elif (
                        requested_us is not None
                        and await _closed_since(conn, tenant_id, device_id, requested_us)
                        is not None
                    ):
                        refusal = "superseded_by_close"
                    if (
                        refusal
                        # A republish of this very OPEN is classified by the insert below.
                        and not await conn.fetchval(
                            "SELECT EXISTS (SELECT 1 FROM device_commands_log "
                            "WHERE tenant_id = $1::uuid AND command_id = $2)",
                            tenant_id,
                            command_id,
                        )
                    ):
                        raise _ExistingCommand(refusal)
                    if await conn.fetchval(
                        _STILL_OPEN_SQL, tenant_id, device_id, *_WIRE_ALIASES, command_id
                    ):
                        raise _ExistingCommand("device_already_open")
                    if await conn.fetchval(
                        _CLOSE_UNCONFIRMED_SQL, tenant_id, device_id, *_WIRE_ALIASES, command_id
                    ):
                        raise _ExistingCommand("earlier_close_unconfirmed")
                inserted = await conn.execute(
                    """INSERT INTO device_commands_log
                        (tenant_id, rule_id, device_id, command, payload, status, mqtt_topic,
                         triggered_by, command_id, delivery_state, queued_at, ack_deadline)
                        VALUES ($1::uuid, $2::uuid, $3, $4, $5, 'queued', $6, $7, $8,
                                'queued', $9, $10)
                        ON CONFLICT (tenant_id, command_id) WHERE command_id IS NOT NULL
                        DO NOTHING""",
                    tenant_id,
                    rule_id if rule_id else None,
                    device_id,
                    command,
                    json.dumps(payload),
                    f"sahool/actuator/{device_id}/command",
                    triggered_by,
                    command_id,
                    now,
                    cd.ack_deadline(now, ACTUATOR_ACK_TIMEOUT_SECONDS),
                )
                if inserted == "INSERT 0 0":
                    # A second statement sees the winner of a concurrent unique-index
                    # conflict under READ COMMITTED. Compare JSONB structurally in SQL.
                    reason = await _existing_command_reason(
                        conn,
                        tenant_id,
                        command_id,
                        device_id,
                        command,
                        payload,
                        rule_id,
                        triggered_by,
                    )
                    raise _ExistingCommand(reason or "command_id_conflict")
                if inserted != "INSERT 0 1":
                    return False
        return True
    except _ExistingCommand:
        raise
    except Exception as e:
        logger.warning(f"record_command_queued failed for {command_id}: {e}")
        return False


async def log_command(
    rule_id: str | None,
    device_id: str,
    command: str,
    payload: dict,
    status: str,
    tenant_id: str,
    *,
    command_id: str | None = None,
    delivery_state: str | None = None,
    triggered_by: str = "rule",
):
    """Write the command outcome. A tracked write advances only its matching queued row
    to its publish outcome (``published`` | ``simulated`` | ``publish_failed``) and
    starts the ack deadline at publish time. Runs under the tenant's RLS context."""
    if not _pool:
        return
    now = datetime.now(UTC)
    command = _canonical_command(command)
    payload, _dropped = _json_fields(payload)  # as `record_command_queued` stored it
    tracked = bool(command_id) and delivery_state is not None
    unknown = tracked and delivery_state == cd.QUEUED
    if unknown:
        # The message was handed over and the broker's confirmation did not come. The row stays
        # queued and says why: the device's signed ack settles it, else its deadline makes it
        # `expired` (publication_unconfirmed). An OPEN keeps its hold meanwhile.
        logger.warning("publish outcome unknown for tenant=%s id=%s", tenant_id, command_id)
    try:
        async with _db() as conn:
            async with conn.transaction():
                await _set_tenant(conn, tenant_id)
                if unknown:
                    await conn.execute(
                        """UPDATE device_commands_log SET delivery_reason = $3
                            WHERE tenant_id = $1::uuid AND command_id = $2
                              AND delivery_state = 'queued'""",
                        tenant_id,
                        command_id,
                        cd.OUTCOME_UNKNOWN,
                    )
                    return
                if not tracked:
                    await conn.execute(
                        """INSERT INTO device_commands_log
                            (tenant_id, rule_id, device_id, command, payload, status,
                             mqtt_topic, triggered_by)
                            VALUES ($1::uuid, $2::uuid, $3, $4, $5, $6, $7, $8)""",
                        tenant_id,
                        rule_id if rule_id else None,
                        device_id,
                        command,
                        json.dumps(payload),
                        status,
                        f"sahool/actuator/{device_id}/command",
                        triggered_by,
                    )
                    return
                updated = await conn.execute(
                    # The hold on the next OPEN counts from `published_at` on the database's
                    # clock, so it is written with that clock: a service clock running behind
                    # placed it before the publish, and an older CLOSE then ended the hold.
                    f"""UPDATE device_commands_log
                          SET status=$6, delivery_state=$7::text, ack_deadline=$8,
                              published_at = CASE WHEN $7::text = 'published'
                                                  THEN clock_timestamp() END,
                              delivery_reason = $12
                        WHERE tenant_id=$1::uuid AND command_id=$2 AND device_id=$3
                          AND command=$4 AND delivery_state='queued'
                          AND payload - {_OWN_FIELDS} = $5::jsonb - {_OWN_FIELDS}
                          AND rule_id IS NOT DISTINCT FROM $9::uuid AND triggered_by=$10
                          AND mqtt_topic=$11""",
                    tenant_id,
                    command_id,
                    device_id,
                    command,
                    json.dumps(payload),
                    status,
                    delivery_state,
                    cd.ack_deadline(now, ACTUATOR_ACK_TIMEOUT_SECONDS),
                    rule_id,
                    triggered_by,
                    f"sahool/actuator/{device_id}/command",
                    cd.NOT_HANDED_TO_BROKER if delivery_state == cd.PUBLISH_FAILED else None,
                )
                if updated != "UPDATE 1":
                    logger.warning(
                        "No matching queued row to advance for tenant=%s id=%s",
                        tenant_id,
                        command_id,
                    )
    except Exception as e:
        logger.warning(f"log_command failed: {e}")


_DELIVERY_COLUMNS = (
    "command_id, delivery_state, delivery_reason, queued_at, published_at, ack_deadline, "
    "device_acked_at, device_rejected_at, expired_at"
)


async def expire_overdue_commands(conn, tenant_id: str) -> int:
    """queued/published past ``ack_deadline`` -> ``expired`` (cause: expiry). Caller holds the
    tenant RLS transaction. Returns the number of rows expired."""
    result = await conn.execute(
        """UPDATE device_commands_log
              SET delivery_state = 'expired', expired_at = now(),
                  delivery_reason = CASE WHEN delivery_state = 'queued'
                                         THEN 'publication_unconfirmed'
                                         ELSE 'no_device_ack_before_deadline' END
            WHERE tenant_id = $1::uuid
              AND delivery_state IN ('queued', 'published')
              AND ack_deadline < now()""",
        tenant_id,
    )
    try:
        return int(str(result).rsplit(" ", 1)[-1])
    except ValueError:
        return 0


async def _apply_ack_decision(conn, tenant_id: str, command_id: str, decision) -> None:
    """Persist the state an ack decision allows. Every UPDATE re-checks the source state."""
    if decision.target == cd.DEVICE_ACKED:
        sql = """UPDATE device_commands_log
                    SET delivery_state = 'device_acked', device_acked_at = now(),
                        delivery_reason = $3
                  WHERE tenant_id = $1::uuid AND command_id = $2
                    AND delivery_state = 'published'"""
    elif decision.target == cd.DEVICE_REJECTED:
        sql = """UPDATE device_commands_log
                    SET delivery_state = 'device_rejected', device_rejected_at = now(),
                        delivery_reason = $3
                  WHERE tenant_id = $1::uuid AND command_id = $2
                    AND delivery_state = 'published'"""
    elif decision.target == cd.EXPIRED:
        sql = """UPDATE device_commands_log
                    SET delivery_state = 'expired', expired_at = now(), delivery_reason = $3
                  WHERE tenant_id = $1::uuid AND command_id = $2
                    AND delivery_state IN ('queued', 'published')"""
    else:
        return
    await conn.execute(sql, tenant_id, command_id, decision.reason)


def _ack_keys(tenant_id: str, device_id: str) -> dict:
    """Verification material for one ack topic: the v2 derived key, and v1 only if allowlisted."""
    device_key = ""
    master = os.getenv("CMD_HMAC_MASTER_KEY", "")
    if master:
        try:
            device_key = cs.derive_device_key(master, tenant_id, device_id)
        except cs.SigningError:
            device_key = ""
    legacy = cs.is_legacy_device(
        cs.parse_legacy_devices(os.getenv("ACTUATOR_LEGACY_V1_DEVICES")), tenant_id, device_id
    )
    return {
        "device_key": device_key,
        "legacy_v1": legacy,
        "secret": os.getenv("CMD_HMAC_SECRET", "") if legacy else "",
    }


async def handle_device_ack(topic: str, raw) -> cd.AckDecision | None:
    """One device ack from ``sahool/<tenant>/actuator/<device>/ack``.

    Only a signed ack naming a command id that this tenant published to this device can move
    the command to ``device_acked``/``device_rejected``. Anything else is refused and logged.
    """
    parsed = cd.parse_ack_topic(topic)
    if parsed is None:
        logger.warning(f"device ack ignored: unexpected topic {topic}")
        return None
    tenant_id, device_id = parsed
    if isinstance(raw, bytes | bytearray):
        raw = raw.decode(errors="replace")
    try:
        ack = json.loads(raw)
    except (TypeError, ValueError):
        ack = None
    keys = _ack_keys(tenant_id, device_id)
    now = datetime.now(UTC)
    # Shape/signature first, without touching the database: junk never reaches a query.
    decision = cd.evaluate_ack(
        None, ack, topic_tenant=tenant_id, topic_device=device_id, now=now, **keys
    )
    if decision.reason != "unknown_command":
        logger.warning(f"device ack rejected on {topic}: {decision.reason}")
        return decision
    if _pool is None:
        logger.warning(f"device ack not recorded on {topic}: no database")
        return cd.AckDecision(False, "no_database")
    command_id = ack["id"]
    for attempt in range(_ACK_NOT_YET_PUBLISHED_ATTEMPTS):
        # Normally the publish is about to be recorded, so the ack waits for it. When that does not
        # happen (the broker's confirmation was lost, or the process died), the signed ack itself
        # proves that the message went out.
        last = attempt + 1 == _ACK_NOT_YET_PUBLISHED_ATTEMPTS
        async with _db() as conn:
            async with conn.transaction():
                await _set_tenant(conn, tenant_id)
                row = await conn.fetchrow(
                    f"""SELECT tenant_id::text AS tenant_id, device_id, {_DELIVERY_COLUMNS}
                          FROM device_commands_log
                         WHERE tenant_id = $1::uuid AND command_id = $2
                         FOR UPDATE""",
                    tenant_id,
                    command_id,
                )
                record = dict(row) if row is not None else None
                decision = cd.evaluate_ack(
                    record,
                    ack,
                    topic_tenant=tenant_id,
                    topic_device=device_id,
                    now=datetime.now(UTC),
                    publish_unrecorded=last
                    or (record or {}).get("delivery_reason") == cd.OUTCOME_UNKNOWN,
                    **keys,
                )
                if (
                    decision.target in (cd.DEVICE_ACKED, cd.DEVICE_REJECTED)
                    and record["delivery_state"] == cd.QUEUED
                ):
                    # When it went out is not known: the row's own time is the earliest possible.
                    await conn.execute(
                        """UPDATE device_commands_log
                              SET delivery_state = 'published', status = 'sent',
                                  published_at = COALESCE(published_at, sent_at)
                            WHERE tenant_id = $1::uuid AND command_id = $2
                              AND delivery_state = 'queued'""",
                        tenant_id,
                        command_id,
                    )
                if decision.target is not None:
                    await _apply_ack_decision(conn, tenant_id, command_id, decision)
        if decision.reason != "not_yet_published":
            break
        if not last:
            await asyncio.sleep(_ACK_NOT_YET_PUBLISHED_DELAY_SECONDS)
    if decision.target == cd.DEVICE_ACKED:
        _note_open_acked(tenant_id, command_id)
    elif decision.reason == cd.UNRESOLVED_ACK_REASON:
        _note_end_close_refused(tenant_id, command_id)
    if decision.accepted:
        logger.info(f"device ack {command_id} on {device_id}: {decision.target}")
    else:
        logger.warning(f"device ack rejected on {topic} for {command_id}: {decision.reason}")
    return decision


def _any_command_path_enabled() -> bool:
    return (
        _manual_commands_enabled(FEATURE_MANUAL_ACTUATOR_COMMANDS)
        or _automation_actuation_enabled(FEATURE_AUTOMATION_RULES_ACTUATION)
        or _dispatch_consumer_enabled(FEATURE_DISPATCH_ACTUATOR)
    )


async def mqtt_ack_listener():
    """Subscribe to device acks (real mode, and only while some command path can publish)."""
    if ACTUATOR_MODE != "real":
        logger.info(f"المُشغِّل في وضع {ACTUATOR_MODE} — مستمع إقرارات الأجهزة معطّل")
        return
    if not (_any_command_path_enabled() or _end_close_enabled(FEATURE_ACTUATOR_END_CLOSE)):
        logger.info("لا مسار أوامر مفعَّل — لا اشتراك بإقرارات الأجهزة")
        return
    topic = "sahool/+/actuator/+/ack"
    try:
        host, port = _parse_mqtt_broker_url(MQTT_BROKER_URL)
    except ValueError as e:
        # A malformed broker URL is a configuration error: log it once and stop,
        # instead of letting the task die with an unobserved exception.
        logger.error(f"MQTT ack listener not started: invalid MQTT_BROKER_URL ({e})")
        return
    while True:
        try:
            async with MQTTClient(
                host, port=port, **_mqtt_auth_kwargs(), **_mqtt_transport_kwargs()
            ) as client:
                await client.subscribe(topic, qos=1)
                logger.info(f"MQTT ack listener subscribed: {topic}")
                # aiomqtt >= 2 exposes an async iterator property, not messages().
                async for message in client.messages:
                    try:
                        await handle_device_ack(message.topic.value, message.payload)
                    except Exception as e:
                        logger.warning(f"Ack processing error: {e}")
        except Exception as e:
            logger.error(f"MQTT ack listener crashed: {e}")
            await asyncio.sleep(10)


# ══════════════════════════════════════════════════════════════
# MQTT Sensor Listener (background task)
# ══════════════════════════════════════════════════════════════
async def _handle_telemetry_message(
    topic: str, raw, *, retained: bool = False, **evaluation
) -> list | None:
    """قراءة مستشعر واحدة ⇒ تقييم القواعد، بمستأجرٍ وحقلٍ **من السجلّ** لا من الموضوع (A3).

    الموضوع ``sahool/<tenant>/<field>/telemetry/<sensor>`` والحمولة ``{device_id, value}``.
    أيّ عميل على الوسيط يكتب أيّ موضوع، فالموضوع مفتاحُ بحثٍ فقط: جهازٌ غير مسجَّل أو
    مستأجر/حقل لا يطابق السجلّ ⇒ رفض + تسجيل. قيمة مفقودة/غير رقميّة ⇒ تُتجاهَل القراءة.

    ``evaluation`` is passed on to ``evaluate_rules`` (``later``).
    """
    parts = str(topic).split("/")
    if len(parts) == 6:
        # A different topic prevents treating unauthenticated mesh relay payloads as
        # a gateway's own sensor. The dedicated broker ACL attests the topic device;
        # the registry remains authoritative for tenant and field ownership.
        if not _device_mesh_enabled() or retained:
            return None
        now_ms = int(time.time() * 1000)
        sample = parse_mesh_sample(str(topic), raw, now_ms=now_ms)
        if sample is None:
            return None
        record = await _registry_device(sample.tenant_id, sample.device_id)
        ok, reason = _telemetry_source_gate(
            record, topic_tenant=sample.tenant_id, topic_field=sample.field_id
        )
        if ok and str(record.get("device_id") or "") != sample.device_id:
            ok, reason = False, "registry_device_id_mismatch"
        if not ok:
            _log_mesh_rejection(sample.tenant_id, sample.device_id, reason)
            return None
        if not _mesh_replay.accept(sample, now_ms=now_ms):
            return None
        results = []
        for reading in sample.readings:
            triggered = await evaluate_rules(
                reading.sensor_type,
                reading.value,
                str(record["tenant_id"]),
                str(record["field_id"]),
                **evaluation,
            )
            results.extend(triggered or [])
        return results
    if len(parts) != 5 or parts[0] != "sahool" or parts[3] != "telemetry":
        return None
    topic_tenant, topic_field, sensor_type = parts[1], parts[2], parts[4]
    # The legacy unbound mesh envelope is not an authorised automation source.
    if sensor_type == "mesh":
        return None
    try:
        if isinstance(raw, bytes | bytearray):
            raw = raw.decode()
        payload = json.loads(raw)
    except (TypeError, ValueError, UnicodeError):
        logger.warning(f"telemetry ignored on {topic}: malformed JSON")
        return None
    value = _reading_value(payload)
    if value is None:
        logger.info(f"telemetry ignored on {topic}: missing/non-numeric value")
        return None
    device_id = payload.get("device_id")
    if not isinstance(device_id, str) or not device_id.strip():
        logger.warning(f"telemetry rejected on {topic}: no device_id to attest the source")
        return None
    record = await _registry_device(topic_tenant, device_id.strip())
    ok, reason = _telemetry_source_gate(record, topic_tenant=topic_tenant, topic_field=topic_field)
    if not ok:
        logger.warning(f"telemetry rejected on {topic} from {device_id}: {reason}")
        return None
    return await evaluate_rules(
        sensor_type, value, str(record["tenant_id"]), str(record["field_id"]), **evaluation
    )


# ── a CLOSE does not wait for an OPEN of another reading (ADR-0048, addendum 4) ──
# One reading used to be finished, its openings included, before the next was looked at, for all
# tenants. Now the readings of one field keep their order among themselves, and what they open is
# done in a line of its own per tenant, one after the other as before. A CLOSE waits for neither.
#: Readings of different fields looked at together. It keeps a burst from exhausting the pool.
_READINGS_AT_ONCE = 8


class _Lines:
    """Work done in order within one key and independently of every other key."""

    def __init__(self, at_once: int | None = None) -> None:
        self._last: dict[object, asyncio.Task] = {}
        self._slots = asyncio.Semaphore(at_once) if at_once else None

    def put(self, key: object, work: Callable[[], Awaitable]) -> asyncio.Task:
        task = asyncio.create_task(self._run(self._last.get(key), work))
        self._last[key] = task
        task.add_done_callback(
            lambda done: self._last.pop(key) if self._last.get(key) is done else None
        )
        return task

    async def _run(self, before: asyncio.Task | None, work: Callable[[], Awaitable]) -> None:
        if before is not None:
            await asyncio.wait({before})
        try:
            if self._slots is None:
                await work()
            else:
                async with self._slots:
                    await work()
        except Exception as exc:  # noqa: BLE001
            logger.warning(f"Message processing error: {exc}")


async def mqtt_sensor_listener():
    """Listen to sensor telemetry and evaluate rules."""
    # المستمع يتطلّب وسيطاً حقيقيّاً للاشتراك — يعمل في وضع real فقط. في simulation/
    # disabled لا وسيط (أو لا نشر) ⇒ يُعطَّل المستمع (يطابق سلوك _mqtt_disabled الحاليّ
    # عند الاستنتاج الافتراضيّ، دون تغيير سلوك real).
    if ACTUATOR_MODE != "real":
        logger.info(f"المُشغِّل في وضع {ACTUATOR_MODE} — مستمع MQTT معطّل (لا وسيط للاشتراك)")
        return
    # A1: المستمع لا غرض له إلّا أتمتة القواعد — معطّلة افتراضيّاً ⇒ لا اشتراك أصلاً.
    if not _automation_actuation_enabled(FEATURE_AUTOMATION_RULES_ACTUATION):
        logger.info("أتمتة القواعد معطّلة (FEATURE_AUTOMATION_RULES_ACTUATION) — لا اشتراك")
        return
    topic = "sahool/+/+/telemetry/+"  # tenant/field/telemetry/sensor_type
    readings, openings = _Lines(_READINGS_AT_ONCE), _Lines()
    try:
        host, port = _parse_mqtt_broker_url(MQTT_BROKER_URL)
    except ValueError as e:
        logger.error(f"MQTT listener not started: invalid MQTT_BROKER_URL ({e})")
        return
    while True:
        try:
            async with MQTTClient(
                host, port=port, **_mqtt_auth_kwargs(), **_mqtt_transport_kwargs()
            ) as client:
                await client.subscribe(topic, qos=1)
                if _device_mesh_enabled():
                    await client.subscribe("sahool/+/+/telemetry/+/mesh", qos=1)
                logger.info(f"MQTT listener subscribed: {topic}")
                async for message in client.messages:
                    source = tuple(message.topic.value.split("/")[1:3])  # tenant, field
                    readings.put(
                        source,
                        partial(
                            _handle_telemetry_message,
                            message.topic.value,
                            message.payload,
                            retained=message.retain,
                            later=openings.put,
                        ),
                    )
        except Exception as e:
            logger.error(f"MQTT listener crashed: {e}")
            await asyncio.sleep(10)


# ══════════════════════════════════════════════════════════════
# Lifespan
# ══════════════════════════════════════════════════════════════
@asynccontextmanager
async def lifespan(app: FastAPI):
    global _pool
    if DATABASE_URL:
        # RESTART-POLICY-BYPASSES-DEPENDS-ON-HEALTH-01: retry transient refusals only.
        _pool = await retry_startup_connect(
            asyncpg.create_pool,
            DATABASE_URL,
            min_size=1,
            max_size=5,
            # asyncpg otherwise closes a connection that is returned after 50,000 statements, and on
            # a silent line that close has no bound and cannot be cut (ADR-0048 point 12). Idle
            # connections are still replaced after 5 minutes.
            max_queries=sys.maxsize,
            startup_what="actuator-service database",
        )
        logger.info("✅ DB connected")
        # FINDING-001: ارفض الإقلاع إن تجاوز دور الاتّصال RLS (fail-closed افتراضيّاً).
        from shared.db_role_guard import assert_db_role_rls_safe

        await assert_db_role_rls_safe(_pool, service="actuator-service")
    else:
        logger.warning("DATABASE_URL not set — command logging disabled")

    # Start background MQTT listener (احتفظ بالمرجع لمنع GC المبكّر)
    app.state.mqtt_task = asyncio.create_task(mqtt_sensor_listener())
    # إقرارات الأجهزة (v238): تنقل الأمر من published إلى device_acked/device_rejected.
    app.state.ack_task = asyncio.create_task(mqtt_ack_listener())
    # جسر القرار: حلقة استهلاك طلبات التنفيذ المحكومة (default-OFF fail-closed).
    if _dispatch_consumer_enabled(FEATURE_DISPATCH_ACTUATOR):
        if ACTUATOR_MODE == "real" and _water_assertion_key() is None:
            logger.error(
                "ACTUATOR_WATER_ASSERTION_KEY is missing or too short: governed OPEN waits for the water owner"
            )
        app.state.dispatch_task = asyncio.create_task(dispatch_consumer_loop())
    # Any path that can open a valve can leave a check or a CLOSE to repeat, not only dispatch.
    if _any_command_path_enabled():
        app.state.repeat_task = asyncio.create_task(repeat_loop())
    # Whatever path is enabled now: an opening from before a restart still has to be ended.
    if _end_close_enabled(FEATURE_ACTUATOR_END_CLOSE) and ACTUATOR_MODE != "disabled":
        app.state.end_close_task = asyncio.create_task(end_close_loop())
        app.state.openings_task = asyncio.create_task(openings_loop())
    logger.info("🔧 Actuator Service ready — Scene Linkage active")
    yield
    if _pool:
        await _pool.close()


app = FastAPI(title="SAHOOL Actuator Service", version="9.1.0", lifespan=lifespan)
# ✅ OTEL
try:
    from opentelemetry.instrumentation.fastapi import FastAPIInstrumentor

    FastAPIInstrumentor.instrument_app(app)
except ImportError:
    logger.debug("OTEL غير مثبّت — التتبّع معطّل (اختياري)")


# ══════════════════════════════════════════════════════════════
# API Endpoints
# ══════════════════════════════════════════════════════════════
class CommandRequest(BaseModel):
    device_id: str
    command: str
    payload: dict = Field(default_factory=dict)
    tenant_id: str = "default"
    user_id: int | None = None
    source: str = "api"  # api|manual|schedule


# ══════════════════════════════════════════════════════════════
# تسجيل الراوترات (تفكيك محفوظ السلوك)
# مُعالِجات المسارات نُقلت إلى حزمة ``routers/`` (commands/health/metrics) وتُضمَّن
# تلقائيّاً بلا prefix — المسارات/الأوامر/التبعيّات الأمنيّة مطابقة بايت-ببايت. يُستدعى
# هنا في نهاية الملفّ بعد تعريف ``app`` وكلّ الرموز المشتركة (يُحلّ الاستيراد الدائريّ).
# نضمن أنّ مجلّد الخدمة على ``sys.path`` كي يُستورَد ``router_registry``/``routers``
# سواء حُمِّل main كحزمة (PYTHONPATH=service) أو نُفِّذ بمساره (spec_from_file_location).
# ══════════════════════════════════════════════════════════════
import sys as _sys  # noqa: E402
from pathlib import Path as _Path  # noqa: E402

_svc_dir = str(_Path(__file__).resolve().parent)
if _svc_dir not in _sys.path:
    _sys.path.insert(0, _svc_dir)

from router_registry import register_routers  # noqa: E402

register_routers(app)

# إعادة تصدير مُعالِجات مُنتقاة إلى فضاء ``main`` (نمط soil-service): بعض حُرّاس السلامة
# تستورد المُعالِج من ``main`` مباشرةً لا عبر HTTP. **best-effort** كـregister_routers:
# في تشغيل مجمّع قد يكون ``sys.modules['routers']`` لخدمة أخرى (تلوّث monorepo) فلا يوجد
# ``routers.health`` — لا نُسقِط تحميل main (المُختبِر الذي يحتاج main.health يعزل sys.modules).
try:
    from routers.health import health  # noqa: E402,F401
except Exception:  # noqa: BLE001
    pass

if __name__ == "__main__":
    import uvicorn

    uvicorn.run(app, host="0.0.0.0", port=8000)
