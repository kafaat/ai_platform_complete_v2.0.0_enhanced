"""هويّةٌ لكلّ خدمة ومواضيعُها وحدَها — ``NATS-AUTHORIZATION-NOT-ENFORCED``.

**العطلُ مقيسٌ على main@1cb6cd6c:** اعتمادٌ **واحد** (``$NATS_USER``/``$NATS_PASSWORD``) تحمله
ثلاثَ عشرةَ خدمة في ``NATS_URL``، و``nats/nats.conf`` بلا ``permissions``. فكلُّ خدمةٍ معتمَدة
تنشر على **أيّ** موضوع (عاملُ النبات ينشر ``sahool.events.*`` باسم المنصّة)، وتشترك في
``_INBOX.>`` فتقرأ ما يُسلِّمه JetStream لوكيل الإشعارات، وتحذف الدفقَ ``sahool`` كلَّه. وثلاثٌ
منها (soil · weather-service · telegram-bot) لا عميلَ NATS فيها أصلاً.

**وما يحرسه هذا الملفّ طبقتان:**

① **عقدٌ ساكنٌ مُشتقٌّ من الشيفرة لا من تخمين** (``unit``): كلُّ عميلٍ في compose هويّةٌ في
   nats.conf باسمه بكلمة مرورٍ ``:?`` لا يشاركها أحد · لا هويّةَ تنشر أو تشترك ``>`` · صندوقُ
   الردّ باسم صاحبه (والعميلُ يمرّره) · ومواضيعُ كلِّ هويّةٍ **تُطابِق** ما تنشره شيفرتُها أو
   تشترك فيه — ولا سيّما عمّالُ phase-runtime المجمَّدون، إذ رفضُ الإذن عندهم **صامت**.

② **إثباتٌ حيّ على nats-server حقيقيّ** (``integration``، يُتخطّى بلا الملفّ التنفيذيّ ويفشل
   بدله مع ``NATS_LEAST_PRIVILEGE_LIVE_REQUIRED=1``): nats.conf نفسُه بمادّة TLS يولّدها
   ``scripts/tls/ensure_service_tls.sh`` الحقيقيّ — المجهولُ وكلمةُ المرور الخاطئة والنصُّ الصريح
   والعميلُ الذي لا يثق بـCA الوسيط كلُّها تُرفَض؛ وكلُّ هويّةٍ تفعل ما لها ويُرفَض ما لغيرها؛
   ومسارُ JetStream الحقيقيّ (الدفق · المستهلكون · PubAck · الإقرار) يعمل بدوال الشيفرة نفسِها.
   الملفُّ التنفيذيّ: ``NATS_SERVER_BIN`` أو ``NOTIFICATION_TEST_NATS_SERVER`` أو ``nats-server``.
"""

from __future__ import annotations

import ast
import asyncio
import contextlib
import importlib
import json
import os
import re
import secrets
import shutil
import socket
import ssl
import subprocess
import sys
import time
import urllib.request
import uuid
from pathlib import Path

import pytest
import yaml

ROOT = Path(__file__).resolve().parents[1]
CONF = ROOT / "nats" / "nats.conf"
COMPOSE = ROOT / "docker-compose.v9.yml"
PLATFORM = ROOT / "services" / "sahool-platform"
TLS_SCRIPT = ROOT / "scripts" / "tls" / "ensure_service_tls.sh"
BROKER = "sahool-nats"
NOTIFICATION = "sahool-notification-agent"
STREAM = "sahool"

#: خدماتٌ كانت تحمل كلمةَ مرور الوسيط ولا عميلَ NATS فيها — مقيسٌ بـgrep لا مظنون.
NON_CLIENTS = {
    "sahool-soil-service": ROOT / "services" / "soil-service",
    "sahool-weather-service": ROOT / "services" / "weather-service",
    "sahool-telegram-bot": ROOT / "bots" / "telegram",
}

#: أين يتّصل كلُّ عميلِ JetStream (يحتاج صندوقَ ردّ) — المسارُ الذي يجب أن يمرّر ``inbox_prefix``.
INBOX_CLIENTS = {
    "sahool-platform": PLATFORM / "api" / "main.py",
    "sahool-canonical-execution-learning-worker": PLATFORM
    / "workers"
    / "canonical_execution_learning_worker.py",
    "sahool-vegetation-analysis": ROOT
    / "services"
    / "vegetation-analysis-service"
    / "vegetation_runtime.py",
    "sahool-reservation-dispatch-relay-worker": PLATFORM
    / "api"
    / "irrigation_dispatch_relay_worker.py",
    "sahool-phase-runtime-outbox-worker": PLATFORM / "api" / "phase_runtime_workers.py",
}

#: عمّالُ phase-runtime: وضعُ الأمر في compose ⇒ الدالّةُ التي تنشر.
PHASE_WORKERS = {
    "sahool-phase-runtime-outbox-worker": "run_outbox_once",
    "sahool-plugin-runtime-worker": "run_plugin_once",
    "sahool-model-registry-worker": "run_model_registry_once",
    "sahool-actuator-dispatch-worker": "run_actuator_once",
}

JS_ADMIN = re.compile(
    r"^\$JS\.(>|API\.>|API\.STREAM\.(DELETE|PURGE|UPDATE|MSG\.DELETE)\b|API\.CONSUMER\.DELETE\b)"
)


# ══ قارئُ nats.conf ══════════════════════════════════════════════════════════
#
# صيغةُ الوسيط (شبيهة HOCON): خرائطُ ``{}`` · مصفوفاتٌ ``[]`` · ``key: value`` أو ``key = value``
# أو ``key {…}`` · نصوصٌ مقتبسة أو عارية · تعليقاتٌ ``#``. قارئٌ صغيرٌ لهذا الجزء وحدَه — يُقرأ
# به الملفُّ **كما يقرؤه الوسيط** بدل تعابيرَ نمطيّةٍ تُخطئ حدودَ الكتل.

_TOKEN = re.compile(r'\s+|#[^\n]*|//[^\n]*|"(?:[^"\\]|\\.)*"|[{}\[\]]|[,:=]|[^\s{}\[\],:=#"]+')


def _tokens(text: str) -> list[str]:
    out = []
    for match in _TOKEN.finditer(text):
        tok = match.group(0)
        if tok.isspace() or tok.startswith(("#", "//")) or tok in {",", ":", "="}:
            continue
        out.append(tok)
    return out


def _parse(tokens: list[str], pos: int = 0, *, until: str | None = None):
    result: dict = {}
    while pos < len(tokens) and tokens[pos] != until:
        key = tokens[pos].strip('"')
        value, pos = _value(tokens, pos + 1)
        assert key not in result, f"مفتاحٌ مكرّر في nats.conf: {key}"
        result[key] = value
    return result, pos + 1


def _value(tokens: list[str], pos: int):
    tok = tokens[pos]
    if tok == "{":
        return _parse(tokens, pos + 1, until="}")
    if tok == "[":
        items, pos = [], pos + 1
        while tokens[pos] != "]":
            item, pos = _value(tokens, pos)
            items.append(item)
        return items, pos + 1
    return (tok[1:-1] if tok.startswith('"') else tok), pos + 1


def _conf() -> dict:
    return _parse(_tokens(CONF.read_text(encoding="utf-8")))[0]


def _users() -> dict[str, dict]:
    users = _conf()["authorization"]["users"]
    names = [u["user"] for u in users]
    assert len(names) == len(set(names)), f"هويّةٌ مكرّرة: {names}"
    return {u["user"]: u for u in users}


def _allow(user: dict, direction: str) -> list[str]:
    return list((user.get("permissions") or {}).get(direction, {}).get("allow", []))


def _matches(pattern: str, subject: str) -> bool:
    """مطابقةُ مواضيع NATS رمزاً رمزاً: ``*`` رمزٌ واحد، و``>`` رمزٌ فأكثر في الذيل."""
    pat, sub = pattern.split("."), subject.split(".")
    for i, token in enumerate(pat):
        if token == ">":
            return len(sub) > i
        if i >= len(sub) or (token != "*" and token != sub[i]):
            return False
    return len(pat) == len(sub)


def _services() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))["services"]


def _clients() -> dict[str, str]:
    return {
        name: str(svc["environment"]["NATS_URL"])
        for name, svc in _services().items()
        if isinstance(svc.get("environment"), dict) and "NATS_URL" in svc["environment"]
    }


_URL = re.compile(
    r"^tls://(?P<user>[a-z0-9-]+):\$\{(?P<var>[A-Z0-9_]+):\?[^}]+\}@sahool-nats:4222$"
)


def _platform_import(module: str):
    for path in (str(PLATFORM), str(PLATFORM / "api"), str(ROOT)):
        if path not in sys.path:
            sys.path.insert(0, path)
    return importlib.import_module(module)


def _canonical_worker():
    return _platform_import("workers.canonical_execution_learning_worker")


def _canonical_base() -> str:
    """قاعدةُ أسماء المستهلكين كما تُسلِّمها compose — الأسماءُ المأذونةُ مشتقّةٌ منها."""
    env = _services()["sahool-canonical-execution-learning-worker"]["environment"]
    base = re.fullmatch(
        r"\$\{CANONICAL_LEARNING_DURABLE:-([^}]+)\}", str(env["CANONICAL_LEARNING_DURABLE"])
    )
    assert base, env["CANONICAL_LEARNING_DURABLE"]
    return base[1]


def _canonical_durables() -> list[str]:
    worker = _canonical_worker()
    return [worker.durable_for_subject(_canonical_base(), s) for s in worker.SUBJECTS]


def _notification_durables() -> list[str]:
    from shared import notification_consumers

    legacy = [name for _, name in notification_consumers.SUBSCRIPTIONS]
    return legacy + [notification_consumers.queue_name(n) for n in legacy]


# ══ ① العقدُ الساكن ══════════════════════════════════════════════════════════


@pytest.mark.unit
def test_every_connecting_service_has_its_own_identity_and_nothing_else_does():
    users = _users()
    clients = _clients()
    assert sorted(users) == sorted(clients), (
        "هويّاتُ nats.conf لا تطابق عملاءَ compose:\n"
        f"  بلا عميل: {sorted(set(users) - set(clients))}\n  بلا هويّة: {sorted(set(clients) - set(users))}"
    )
    assert len(users) == 9, "تغيّر عددُ الهويّات — راجِع أنّ الجديدةَ مشتقّةٌ من شيفرتها ثمّ حدّثه"
    broker_env = _services()[BROKER]["environment"]
    seen: dict[str, str] = {}
    for name, url in clients.items():
        m = _URL.fullmatch(url)
        assert m, f"{name}: NATS_URL ليس tls://<هويّة>:${{VAR:?…}}@sahool-nats:4222 — {url}"
        assert m["user"] == name, f"{name} يتّصل بهويّة {m['user']} — كلُّ خدمةٍ بهويّتها وحدَها"
        var = m["var"]
        assert users[name]["password"] == f"${var}", (
            f"{name}: كلمةُ المرور في العنوان ({var}) ليست التي يقرؤها الوسيط لهذه الهويّة"
        )
        assert var not in seen, f"{name} و{seen.get(var)} يتشاركان {var} — هويّتان باعتمادٍ واحد"
        seen[var] = name
        assert f"${{{var}:?" in str(broker_env.get(var, "")), (
            f"sahool-nats لا يرث {var} بـ`:?` — سرٌّ افتراضيّ أو إقلاعٌ بلا اعتماد"
        )
    assert sorted(broker_env) == sorted(seen), "الوسيطُ يرث متغيّراتٍ لا هويّةَ لها (أو ينقصه بعضُها)"


@pytest.mark.unit
def test_no_credential_is_committed_and_no_shared_one_remains():
    text = " ".join(_tokens(CONF.read_text(encoding="utf-8")))  # بلا التعليقات
    for user in _users().values():
        assert str(user["password"]).startswith("$NATS_"), f"سرٌّ حرفيٌّ في nats.conf: {user['user']}"
    for name, svc in _services().items():
        env = yaml.safe_dump(svc.get("environment") or {}, allow_unicode=True)
        for legacy in ("${NATS_USER", "${NATS_PASSWORD", "${NATS_URL"):
            assert legacy not in env, (
                f"{name}: {legacy}… عاد إلى compose — اعتمادٌ مشترك يُبطِل الهويّات"
            )
    assert "$NATS_USER" not in text and "$NATS_PASSWORD" not in text


@pytest.mark.unit
def test_services_without_a_nats_client_carry_no_broker_credential():
    """كلمةُ مرورٍ في حاويةٍ لا تستعملها امتيازٌ بلا وظيفة — يُسرَق ولا يُفتقَد."""
    for name, source in NON_CLIENTS.items():
        env = _services()[name].get("environment") or {}
        assert not any(
            "NATS" in str(k) or "nats://" in str(v) or "tls://" in str(v) for k, v in env.items()
        ), f"{name} يحمل اعتمادَ الوسيط"
        code = "\n".join(
            p.read_text(encoding="utf-8") for p in source.rglob("*.py") if "test" not in p.name
        )
        assert not re.search(r"^\s*(import nats|from nats)\b|nats\.connect\(", code, re.M), (
            f"{name} صار عميلَ NATS — يحتاج هويّةً في nats.conf لا اعتماداً مشتركاً"
        )


@pytest.mark.unit
def test_anonymous_is_refused_and_an_identity_without_permissions_inherits_nothing():
    conf = _conf()
    assert "no_auth_user" not in conf and "no_auth_user" not in conf["authorization"]
    assert "accounts" not in conf, "حساباتٌ تُغيّر نموذجَ العزل — لم تُصمَّم هنا"
    default = conf["authorization"]["default_permissions"]
    assert default == {"publish": {"deny": [">"]}, "subscribe": {"deny": [">"]}}, default
    for name, user in _users().items():
        assert user.get("permissions"), f"{name} بلا permissions"


@pytest.mark.unit
def test_no_identity_publishes_or_subscribes_everything_or_administers_jetstream():
    offenders = []
    for name, user in _users().items():
        for direction in ("publish", "subscribe"):
            for subject in _allow(user, direction):
                if subject in {">", "*", "sahool.>", "$JS.>", "$JS.API.>"}:
                    offenders.append(f"{name} {direction} {subject}")
                if direction == "publish" and JS_ADMIN.match(subject):
                    offenders.append(f"{name} يدير JetStream: {subject}")
    assert not offenders, "\n  ".join(["امتيازٌ أوسعُ من الحاجة:", *offenders])


@pytest.mark.unit
def test_reply_inboxes_are_private_to_their_owner():
    """``_INBOX.>`` يحمل تسليمَ مستهلكي وكيل الإشعارات — فمن اشترك فيه قرأ الأحداثَ كلَّها.

    لكلّ هويّةٍ ``_INBOX_<الهويّة>.>``، والعميلُ يمرّر ``inbox_prefix`` المطابق — وإلّا لا يصل
    ردُّ JetStream فيفشل بمهلة. الاستثناءُ الوحيد وكيلُ الإشعارات (مستهلكوه القائمون تُسلِّم إلى
    ``_INBOX.<nuid>`` و``queue_v1`` إلى ``_INBOX.sahool.notification.*``).
    """
    offenders = []
    for name, user in _users().items():
        inboxes = [s for s in _allow(user, "subscribe") if s.startswith("_INBOX")]
        expected = ["_INBOX.>"] if name == NOTIFICATION else [f"_INBOX_{name}.>"]
        if inboxes and inboxes != expected:
            offenders.append(f"{name}: {inboxes} (المتوقَّع {expected})")
    assert not offenders, "\n  ".join(["صناديقُ ردٍّ غيرُ خاصّة:", *offenders])
    for name, path in INBOX_CLIENTS.items():
        assert f"_INBOX_{name}.>" in _allow(_users()[name], "subscribe")
        tree = ast.parse(path.read_text(encoding="utf-8"))
        literals = {
            n.value
            for n in ast.walk(tree)
            if isinstance(n, ast.Constant) and isinstance(n.value, str)
        }
        assert {s for s in literals if s.startswith("_INBOX")} == {f"_INBOX_{name}"}, (
            f"{path.relative_to(ROOT)} لا يحمل صندوقَ الردّ `_INBOX_{name}` وحدَه"
        )
        connects = [
            n
            for n in ast.walk(tree)
            if isinstance(n, ast.Call)
            and isinstance(n.func, ast.Attribute)
            and n.func.attr == "connect"
            and isinstance(n.func.value, ast.Name)
            and n.func.value.id == "nats"
        ]
        assert connects, f"{path.relative_to(ROOT)}: لا nats.connect — تغيّر موضعُ الاتّصال"
        for call in connects:
            assert "inbox_prefix" in {k.arg for k in call.keywords}, (
                f"{path.relative_to(ROOT)}:{call.lineno} يتّصل بلا inbox_prefix — ردودُه تُسقَط"
            )


def _phase_worker_literals() -> dict[str, set[str]]:
    tree = ast.parse((PLATFORM / "api" / "phase_runtime_workers.py").read_text(encoding="utf-8"))
    out: dict[str, set[str]] = {}
    for fn in tree.body:
        if isinstance(fn, ast.AsyncFunctionDef) and fn.name in PHASE_WORKERS.values():
            out[fn.name] = {
                call.args[0].value
                for call in ast.walk(fn)
                if isinstance(call, ast.Call)
                and isinstance(call.func, ast.Name)
                and call.func.id == "_publish_nats"
                and call.args
                and isinstance(call.args[0], ast.Constant)
            }
    return out


def _runtime_event_types() -> set[str]:
    """``persist_runtime_event(event_type="…")`` — ما يضعه أيُّ مسارٍ في ``runtime_event_outbox``."""
    found = set()
    for path in (PLATFORM / "api").rglob("*.py"):
        tree = ast.parse(path.read_text(encoding="utf-8"))
        for call in ast.walk(tree):
            if (
                isinstance(call, ast.Call)
                and getattr(call.func, "id", getattr(call.func, "attr", None))
                == "persist_runtime_event"
            ):
                for kw in call.keywords:
                    if kw.arg == "event_type":
                        assert isinstance(kw.value, ast.Constant), (
                            f"{path.relative_to(ROOT)}:{call.lineno} نوعُ حدثٍ غيرُ حرفيّ — لا يُشتقّ موضوعُه"
                        )
                        found.add(kw.value.value)
    return found


@pytest.mark.unit
def test_frozen_phase_workers_may_publish_exactly_what_their_code_publishes():
    """رفضُ الإذن عند هؤلاء **صامت** (Core NATS بلا إقرار؛ مقيسٌ حيّاً أدناه): الصفُّ يُوسَم
    ``published`` والرسالةُ مرفوضة. فالقائمةُ تُطابِق الشيفرةَ **بالتمام** — لا نقصانَ يُضيّع
    الأحداثَ صامتاً، ولا زيادةَ امتياز."""
    from shared.marketplace_ecosystem_phase12 import KNOWN_HOOKS
    from shared.runtime_worker_contracts import runtime_event_subject as dotted

    source = (PLATFORM / "api" / "phase_runtime_workers.py").read_text(encoding="utf-8")
    assert (
        'receipt"]["subject"]' in source
        and 'runtime_event_subject(str(row["event_type"]))' in source
    ), "تغيّر تحويلُ المواضيع الديناميكيّة في العامل — أعِد اشتقاقَها"
    literals = _phase_worker_literals()
    derived = {
        "run_outbox_once": {dotted(t) for t in _runtime_event_types()},
        "run_plugin_once": {dotted(h) for h in KNOWN_HOOKS},
        "run_model_registry_once": set(),
        "run_actuator_once": set(),
    }
    users = _users()
    for service, fn in PHASE_WORKERS.items():
        command = " ".join(str(x) for x in _services()[service]["command"])
        mode = {
            "run_outbox_once": "outbox",
            "run_plugin_once": "plugin",
            "run_model_registry_once": "model",
            "run_actuator_once": "actuator",
        }[fn]
        assert command.endswith(f"api.phase_runtime_workers {mode}"), (service, command)
        expected = literals[fn] | derived[fn]
        assert expected, f"{fn}: لا مواضيعَ مُشتقّة — انهار الاستخراج"
        assert set(_allow(users[service], "publish")) == expected, (
            f"{service}: إذنُ النشر ≠ ما تنشره {fn}\n"
            f"  ناقص (يُرفَض صامتاً): {sorted(expected - set(_allow(users[service], 'publish')))}\n"
            f"  زائد: {sorted(set(_allow(users[service], 'publish')) - expected)}"
        )
        # Only the outbox worker reads anything: the stream's answer, in its own inbox.
        reads = {"allow": [f"_INBOX_{service}.>"]} if fn == "run_outbox_once" else {"deny": [">"]}
        assert users[service]["permissions"]["subscribe"] == reads, service


def _phase_worker_event_subjects() -> dict[str, dict[str, str]]:
    """CONN-04: ما **تحسبه شيفرةُ العاملَين نفسُها** موضوعاً لكلّ نوع حدثٍ مُشتقّ — لا نسخة.

    * outbox: ``build_outbox_action`` الحقيقيّ (العاملُ ينشر ``action["receipt"]["subject"]``).
    * plugin: **تعبيرُ الموضوع نفسُه** من حلقة الأحداث في ``run_plugin_once``، مُقيَّماً في
      فضاء أسماء الوحدة الحقيقيّ — فإن أُعيد التحويلُ القديم إلى العامل احمرّ هذا الشاهد.
    """
    from shared.marketplace_ecosystem_phase12 import KNOWN_HOOKS
    from shared.runtime_worker_contracts import build_outbox_action

    workers = _platform_import("api.phase_runtime_workers")
    source = (PLATFORM / "api" / "phase_runtime_workers.py").read_text(encoding="utf-8")
    assert 'subject = action["receipt"]["subject"]' in source, "العاملُ لم يعُد ينشر موضوعَ العقد"
    outbox = {
        t: build_outbox_action(
            nats_url="nats://witness:4222", event_type=t, attempts=0, max_attempts=1
        )["receipt"]["subject"]
        for t in _runtime_event_types()
    }
    fn = next(
        n
        for n in ast.walk(ast.parse(source))
        if isinstance(n, ast.AsyncFunctionDef) and n.name == "run_plugin_once"
    )
    dynamic = [
        call.args[0]
        for call in ast.walk(fn)
        if isinstance(call, ast.Call)
        and getattr(call.func, "id", None) == "_publish_nats"
        and call.args
        and not isinstance(call.args[0], ast.Constant)
    ]
    assert len(dynamic) == 1, f"run_plugin_once: {len(dynamic)} موضوعٌ ديناميكيّ (المتوقَّع واحد)"
    expr = compile(ast.Expression(dynamic[0]), "<run_plugin_once subject>", "eval")
    plugin = {
        h: eval(expr, dict(vars(workers)), {"row": {"event_type": h}})  # noqa: S307
        for h in KNOWN_HOOKS
    }
    return {"run_outbox_once": outbox, "run_plugin_once": plugin}


@pytest.mark.unit
def test_conn04_phase_worker_events_reach_the_canonical_domain_consumer():
    """CONN-04 (CONNECTIVITY-AUDIT-20260910 · NATS-SUBJECT-NAMESPACE-CONTRACT-DIVERGENCE).

    كلُّ حدثٍ ينشره عاملا phase-runtime يطابق مستهلكَ الإشعارات الكنسيّ ``sahool.events.>``
    (``shared/notification_consumers.py``)، بصيغة v11/v18 ``'sahool.events.' || event_type``
    حرفيّاً (نوعُ الحدث بلا تحويل)، ويأذن به الوسيط لهويّة العامل. على التحويل القديم
    ``sahool.<event_type بنقاطٍ بدل _>`` يحمرّ: ``sahool.field.updated`` لا يطابق المستهلك.
    """
    from shared import notification_consumers

    consumer = {d: s for s, d in notification_consumers.SUBSCRIPTIONS}["notif_domain_events"]
    assert consumer == "sahool.events.>"
    for migration in ("v11_events_bus.sql", "v18_entity_ids_text.sql"):
        text = (ROOT / "migrations" / migration).read_text(encoding="utf-8")
        assert "'sahool.events.' || p_event_type" in text, migration
    users = _users()
    identity = {
        "run_outbox_once": "sahool-phase-runtime-outbox-worker",
        "run_plugin_once": "sahool-plugin-runtime-worker",
    }
    for fn, subjects in _phase_worker_event_subjects().items():
        assert subjects, f"{fn}: لا أنواعَ أحداثٍ مُشتقّة — انهار الاستخراج"
        missed = {t: s for t, s in subjects.items() if not _matches(consumer, s)}
        assert not missed, f"{fn}: أحداثٌ لا يستلمها {consumer}: {missed}"
        drift = {t: s for t, s in subjects.items() if s != f"sahool.events.{t}"}
        assert not drift, f"{fn}: الموضوعُ ≠ 'sahool.events.' || event_type (v11/v18): {drift}"
        allowed = _allow(users[identity[fn]], "publish")
        refused = sorted(s for s in subjects.values() if not any(_matches(p, s) for p in allowed))
        assert not refused, f"{identity[fn]}: الوسيطُ يرفض صامتاً: {refused}"


TENANT_UUID = "11111111-1111-4111-8111-111111111111"


def _worker_publish_call(fn_name: str) -> tuple:
    """نداءُ ``_publish_nats`` الديناميكيّ في دالّة العامل: (تعبيرُ الموضوع، تعبيرُ الغلاف) مُترجَمَين."""
    source = (PLATFORM / "api" / "phase_runtime_workers.py").read_text(encoding="utf-8")
    fn = next(
        n
        for n in ast.walk(ast.parse(source))
        if isinstance(n, ast.AsyncFunctionDef) and n.name == fn_name
    )
    calls = [
        c
        for c in ast.walk(fn)
        if isinstance(c, ast.Call)
        and getattr(c.func, "id", None) == "_publish_nats"
        and len(c.args) == 2
        and not isinstance(c.args[0], ast.Constant)
    ]
    assert len(calls) == 1, f"{fn_name}: {len(calls)} نشرٌ ديناميكيّ (المتوقَّع واحد)"
    msg_id = next((k.value for k in calls[0].keywords if k.arg == "msg_id"), None)
    exprs = list(calls[0].args) + ([msg_id] if msg_id is not None else [])
    return tuple(
        compile(ast.Expression(arg), f"<{fn_name} arg{i}>", "eval") for i, arg in enumerate(exprs)
    )


def _worker_row(table: str, *, event_type: str, tenant: str | None) -> dict:
    """صفٌّ بأعمدة ما تُطالِب به شيفرةُ العامل نفسُها (``RUNTIME_EVENT_ENVELOPE_COLUMNS``)."""
    import datetime
    import uuid

    from shared.runtime_worker_contracts import RUNTIME_EVENT_ENVELOPE_COLUMNS

    values = {
        "id": uuid.uuid4(),
        "tenant_id": None if tenant is None else uuid.UUID(tenant),
        "event_id": f"evt-{event_type}",
        "event_type": event_type,
        "payload": json.dumps({"field_id": "f1"}),  # jsonb نصّاً كما يُعيده asyncpg بلا codec
        "attempts": 0,
        "aggregate_type": "plan",
        "aggregate_id": "plan-1",
        "created_at": datetime.datetime(2026, 11, 14, 9, 0, tzinfo=datetime.UTC),
    }
    path = {"runtime_event_outbox": "outbox", "marketplace_plugin_runtime_events": "plugin"}[table]
    cols = [c.strip().removeprefix("t.") for c in RUNTIME_EVENT_ENVELOPE_COLUMNS[path].split(",")]
    return {c: values[c] for c in cols} | {"claim_token": uuid.uuid4()}


async def _publish_through_worker(
    monkeypatch, fn_name: str, row: dict, headers_out: list | None = None
) -> tuple[str, bytes]:
    """يُقيِّم موضوعَ النشر وغلافَه من شيفرة ``fn_name`` على ``row`` ثمّ يمرّ بـ``_publish_nats``
    الحقيقيّ — والوسيطُ وحده مُستبدَل (يلتقط ما يُرسَل على السلك)."""
    import nats
    from shared.runtime_worker_contracts import build_outbox_action

    workers = _platform_import("api.phase_runtime_workers")
    sent: list[tuple[str, bytes]] = []

    class _Wire:
        async def publish(self, subject, data, headers=None):
            sent.append((subject, data))
            if headers_out is not None:
                headers_out.append(headers)

        last_error, max_payload = None, 1024 * 1024

        async def flush(self, timeout=None):
            return None

        async def close(self):
            return None

    async def _connect_stub(*_a, **_k):
        return _Wire()

    monkeypatch.setenv("NATS_URL", "nats://witness:4222")
    monkeypatch.setattr(nats, "connect", _connect_stub)
    subject_expr, envelope_expr, *msg_id_expr = _worker_publish_call(fn_name)
    scope = {"row": row}
    if fn_name == "run_outbox_once":
        scope["subject"] = build_outbox_action(
            nats_url="nats://witness:4222",
            event_type=row["event_type"],
            attempts=0,
            max_attempts=1,
        )["receipt"]["subject"]
    namespace = dict(vars(workers))
    subject = eval(subject_expr, namespace, scope)  # noqa: S307
    envelope = eval(envelope_expr, namespace, scope)  # noqa: S307
    msg_id = eval(msg_id_expr[0], namespace, scope) if msg_id_expr else None  # noqa: S307
    await workers._publish_nats(subject, envelope, msg_id=msg_id)
    assert len(sent) == 1
    return sent[0]


async def _publish_on(
    monkeypatch, subject="sahool.events.a", *, before=None, during=None, drop=False
):
    """``_publish_nats`` on a client that already knows ``before`` and is told ``during``."""
    import nats

    workers = _platform_import("api.phase_runtime_workers")
    sent = []

    class _Client:
        last_error, max_payload = before, 1024 * 1024

        async def publish(self, subject, data, headers=None):
            sent.append(subject)
            self.last_error = during or self.last_error

        async def flush(self, timeout=None):
            if drop:
                raise nats.errors.ConnectionClosedError

        async def close(self):
            return None

    async def connect(*_a, **_k):
        return _Client()

    monkeypatch.setenv("NATS_URL", "nats://witness:4222")
    monkeypatch.setattr(nats, "connect", connect)
    try:
        await workers._publish_nats(subject, {"n": 1})
    except Exception as exc:  # noqa: BLE001 - the caller reads which one
        return sent, exc
    return sent, None


@pytest.mark.unit
async def test_an_error_from_before_the_connection_is_not_the_events(monkeypatch):
    """The client keeps the error of a first login that failed. Read as a refusal, it made a
    worker stop after a notice that had been delivered, with the rest of its rows claimed."""
    from nats.errors import Error

    old = Error("nats: 'Authorization Violation'")
    assert await _publish_on(monkeypatch, before=old) == (["sahool.events.a"], None)
    new = Error("nats: 'Permissions Violation for Publish to \"sahool.events.a\"'")
    for before in (None, old):
        _, exc = await _publish_on(monkeypatch, before=before, during=new)
        assert isinstance(exc, RuntimeError) and str(exc).startswith("nats_refused_event")


@pytest.mark.unit
@pytest.mark.parametrize(
    "words",
    [
        "server shutdown",
        "maximum connections exceeded",
        "maximum account active connections exceeded",
        "slow consumer detected",
        "user authentication expired",
        "connection throttling is active",
    ],
)
async def test_what_the_server_says_of_itself_is_not_the_events_fault(monkeypatch, words):
    from nats.errors import ConnectionClosedError, Error

    _, exc = await _publish_on(monkeypatch, during=Error(f"nats: '{words}'"), drop=True)
    assert isinstance(exc, ConnectionClosedError)


@pytest.mark.unit
async def test_only_words_that_say_not_taken_prove_that_nothing_arrived(monkeypatch):
    """A plugin execution goes back to its queue on this type alone: the server may have taken the
    message before it said anything else."""
    from nats.errors import Error

    workers = _platform_import("api.phase_runtime_workers")
    for words, not_taken in (
        ('Permissions Violation for Publish to "sahool.events.a"', True),
        ("Maximum Payload Violation", True),
        ('Permissions Violation for Subscription to "_INBOX.x"', False),
        ("Account Expired", False),
        ("Unknown Protocol Operation", False),
    ):
        _, exc = await _publish_on(monkeypatch, during=Error(f"nats: '{words}'"))
        assert isinstance(exc, RuntimeError) and str(exc).startswith("nats_refused_event"), words
        assert isinstance(exc, workers.EventRefusedError) is not_taken, words


def _answer(body, status: str | None = None, subject: str = "asked"):
    from types import SimpleNamespace

    data = body if isinstance(body, bytes) else json.dumps(body).encode()
    headers = {"Status": status} if status else None
    return SimpleNamespace(data=data, headers=headers, subject=subject)


@pytest.mark.unit
def test_only_the_declared_streams_answer_says_the_event_is_stored():
    """``published`` is written on this alone. What the stream says of the message counts against
    the event; everything else is an outage, and the event waits."""
    from shared.broker_url import broker_unavailable

    workers = _platform_import("api.phase_runtime_workers")
    stored = {"stream": STREAM, "seq": 7}
    assert workers._require_stored(_answer(stored), "asked") is None
    assert workers._require_stored(_answer(stored | {"duplicate": True}), "asked") is None

    def error(code, err_code, words):
        return _answer({"error": {"code": code, "err_code": err_code, "description": words}})

    for answer in (
        _answer(b"", "503"),
        _answer({"stream": "other", "seq": 7}),
        _answer({"stream": STREAM}),
        _answer({"stream": STREAM, "seq": 0}),
        _answer({}),
        _answer(b"+OK"),
        _answer([STREAM, 7]),
        error(503, 10023, "insufficient resources"),
        error(400, 10109, "invalid operation on sealed stream"),
        _answer({"error": {"description": "no code"}} | stored),
        _answer({"error": "text"} | stored),
        _answer(stored, subject="sahool.events.x"),
    ):
        with pytest.raises(workers.EventNotStoredError) as held:
            workers._require_stored(answer, "asked")
        assert broker_unavailable(held.value), answer
    for err_code in (10054, 10097):
        with pytest.raises(workers.EventRefusedError) as refused:
            workers._require_stored(error(400, err_code, "exceeds maximum allowed"), "asked")
        assert not broker_unavailable(refused.value)


@pytest.mark.unit
async def test_a_dropped_connection_is_a_refusal_only_when_the_server_named_one(monkeypatch):
    from nats.errors import ConnectionClosedError, Error

    refusal = Error("nats: 'Maximum Payload Violation'")
    _, exc = await _publish_on(monkeypatch, during=refusal, drop=True)
    assert isinstance(exc, RuntimeError) and str(exc).startswith("nats_refused_event")
    _, exc = await _publish_on(monkeypatch, before=refusal, drop=True)
    assert isinstance(exc, ConnectionClosedError), "an old error says nothing about this event"


@pytest.mark.unit
async def test_no_message_repeats_the_brokers_password(monkeypatch):
    """The worker writes them to its log and its heartbeat. A URL parser repeats what it read."""
    import nats

    workers = _platform_import("api.phase_runtime_workers")

    async def connect(*_a, **_k):
        raise ValueError("Port could not be cast to integer value as 'hunter2'")

    monkeypatch.setenv("NATS_URL", "nats://worker:hunter2")
    monkeypatch.setattr(nats, "connect", connect)
    with pytest.raises(ConnectionError) as refused:
        await workers._publish_nats("sahool.events.a", {})
    assert str(refused.value) == "nats_connect_failed: ValueError"
    assert workers._failure_words(ValueError("hunter2")) == "ValueError"
    assert workers._failure_words(ValueError("nats_subject_invalid: 'a b'")) == (
        "ValueError: nats_subject_invalid: 'a b'"
    )


@pytest.mark.unit
@pytest.mark.parametrize("bad", ["a b", "a\nb", "a..b", "a.*", "a.>", "", "x" * 600])
async def test_a_subject_no_server_reads_is_the_events_own_fault(monkeypatch, bad):
    """2.10.0 sends any subject and the server drops the connection for some of these."""
    sent, exc = await _publish_on(monkeypatch, f"sahool.events.{bad}")
    assert sent == [] and isinstance(exc, ValueError) and "nats_subject_invalid" in str(exc)


def _notification_agent():
    import importlib.util

    spec = importlib.util.spec_from_file_location(
        "notification_agent_conn04", ROOT / "agents" / "notification" / "agent.py"
    )
    module = importlib.util.module_from_spec(spec)
    spec.loader.exec_module(module)
    return module


async def _consume(monkeypatch, subject: str, data: bytes):
    """``handle_msg`` الحقيقيّ لوكيل الإشعارات (``notif_domain_events``) على رسالةٍ مُسلَّمة."""
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    agent = _notification_agent()
    js = SimpleNamespace(publish=AsyncMock())
    monkeypatch.setattr(agent, "_js", js)
    monkeypatch.setattr(agent, "get_tenant_subscribers", AsyncMock(return_value=[]))
    msg = SimpleNamespace(
        data=data,
        subject=subject,
        metadata=SimpleNamespace(
            stream=STREAM, sequence=SimpleNamespace(stream=7), num_delivered=1
        ),
        ack=AsyncMock(),
        nak=AsyncMock(),
        term=AsyncMock(),
    )
    await agent.handle_msg(msg)
    dead = [c for c in js.publish.call_args_list if c.args[0] == "sahool.notification.dead_letter"]
    return msg, dead


@pytest.mark.unit
@pytest.mark.parametrize(
    "fn_name, table, event_type",
    [
        ("run_outbox_once", "runtime_event_outbox", "phase9.execution_plan.created"),
        ("run_plugin_once", "marketplace_plugin_runtime_events", "digital_twin.snapshot.created"),
    ],
)
async def test_conn04_worker_envelope_is_accepted_by_the_notification_consumer(
    monkeypatch, fn_name, table, event_type
):
    """قرارُ المالك 2026-11-14: غلافُ event_bus (event_bus.py:780-792) من الصفّ نفسِه.

    الحدثُ المنشور عبر دالّة العامل الحقيقيّة يطابق ``sahool.events.>`` ويقبله فحصُ غلاف
    ``notif_domain_events`` (يُقَرّ، لا يذهب إلى الرسائل الميتة). على الغلاف القديم
    (بلا ``tenant_id``) يحمرّ: ``notification_tenant_required`` ⇒ رسالةٌ ميتة."""
    row = _worker_row(table, event_type=event_type, tenant=TENANT_UUID)
    subject, data = await _publish_through_worker(monkeypatch, fn_name, row)
    assert _matches("sahool.events.>", subject) and subject == f"sahool.events.{event_type}"
    msg, dead = await _consume(monkeypatch, subject, data)
    assert not dead, f"{fn_name}: ذهب إلى الرسائل الميتة: {dead}"
    msg.ack.assert_awaited_once()
    msg.term.assert_not_awaited()
    envelope = json.loads(data)
    assert set(envelope) == {
        "event_id",
        "event_type",
        "tenant_id",
        "entity_type",
        "entity_id",
        "occurred_at",
        "payload",
    }, sorted(envelope)
    assert envelope["event_type"] == event_type == subject.removeprefix("sahool.events.")
    assert envelope["tenant_id"] == TENANT_UUID
    assert envelope["event_id"] == row["event_id"]
    assert envelope["payload"] == {"field_id": "f1"}
    assert envelope["occurred_at"] == "2026-11-14T09:00:00+00:00"
    if table == "runtime_event_outbox":
        assert (envelope["entity_type"], envelope["entity_id"]) == ("plan", "plan-1")
    else:  # لا عمودَ كيانٍ في marketplace_plugin_runtime_events — null لا مُخترَع
        assert (envelope["entity_type"], envelope["entity_id"]) == (None, None)


@pytest.mark.unit
@pytest.mark.parametrize(
    "fn_name, table, event_type",
    [
        ("run_outbox_once", "runtime_event_outbox", "phase9.execution_plan.created"),
        ("run_plugin_once", "marketplace_plugin_runtime_events", "digital_twin.snapshot.created"),
    ],
)
async def test_conn04_worker_events_carry_the_event_id_as_nats_msg_id(
    monkeypatch, fn_name, table, event_type
):
    """Review of #1464 (M1): a republish after a lease expiry must be deduplicated by the
    stream, as the platform OutboxWorker's events are, or a tenant sees the event twice."""
    row = _worker_row(table, event_type=event_type, tenant=TENANT_UUID)
    headers: list = []
    await _publish_through_worker(monkeypatch, fn_name, row, headers_out=headers)
    assert headers == [{"Nats-Msg-Id": row["event_id"]}], headers


@pytest.mark.unit
async def test_conn04_null_tenant_outbox_event_is_published_without_tenant_and_dead_lettered(
    monkeypatch,
):
    """runtime_event_outbox.tenant_id يقبل NULL (v106:8) في التطوير: يُنشَر الحدثُ **بلا**
    ``tenant_id`` (لا GUC ولا افتراض)، ويُرسِله الوكيلُ إلى الرسائل الميتة — مقصودٌ بقرار المالك."""
    row = _worker_row(
        "runtime_event_outbox", event_type="phase9.autonomy_cycle.completed", tenant=None
    )
    subject, data = await _publish_through_worker(monkeypatch, "run_outbox_once", row)
    envelope = json.loads(data)
    assert "tenant_id" not in envelope
    assert envelope["event_type"] == "phase9.autonomy_cycle.completed"
    assert (envelope["entity_type"], envelope["entity_id"]) == ("plan", "plan-1")
    msg, dead = await _consume(monkeypatch, subject, data)
    assert len(dead) == 1, "حدثٌ بلا مستأجِر لم يذهب إلى الرسائل الميتة"
    msg.term.assert_awaited_once()
    msg.ack.assert_not_awaited()


@pytest.mark.unit
def test_the_actuator_subject_is_a_notice_not_a_command_and_nobody_may_consume_it():
    """الأثرُ الفيزيائيّ لا يمرّ بالوسيط — ولا تفتحه هذه الصلاحيّات."""
    subject = "sahool.actuator.dispatch.requested"
    assert _matches("sahool.>", subject) and not _matches(
        "sahool.events.>", subject
    )  # المطابِق نفسُه
    for name, user in _users().items():
        for pattern in _allow(user, "subscribe"):
            assert not _matches(pattern, subject), (
                f"{name} يستطيع الاشتراك في {subject} ({pattern})"
            )
    assert "nats" not in (ROOT / "services" / "actuator-service" / "actuator_runtime.py").read_text(
        encoding="utf-8"
    ).lower().replace("natsu", "")


def _relay_durables() -> list[str]:
    worker = _platform_import("irrigation_dispatch_relay_worker")
    return [
        worker.durable_for_subject(f"sahool.events.{e}") for e in worker.SUPPORTED_DISPATCH_EVENTS
    ]


@pytest.mark.unit
def test_the_relay_may_bind_only_its_own_durables():
    """A6: المُرحِّل مستهلكٌ دائمٌ بإقرار (لا Core) — يُنشئ مستهلكيه بأسمائهم ويُقِرّ عليهم وحدهم."""
    user = _users()["sahool-reservation-dispatch-relay-worker"]
    worker = _platform_import("irrigation_dispatch_relay_worker")
    # رسائلُه الميتة: الموضوعُ مُشتقٌّ من الشيفرة (`DLQ_SUBJECT`) لا منسوخ.
    expected = {"$JS.API.STREAM.NAMES", worker.DLQ_SUBJECT}
    for d in _relay_durables():
        expected |= {
            f"$JS.API.CONSUMER.INFO.{STREAM}.{d}",
            f"$JS.API.CONSUMER.DURABLE.CREATE.{STREAM}.{d}",
            f"$JS.ACK.{STREAM}.{d}.>",
        }
    allowed = set(_allow(user, "publish"))
    assert allowed == expected, (
        f"ناقص: {sorted(expected - allowed)}\n زائد: {sorted(allowed - expected)}"
    )
    assert _allow(user, "subscribe") == ["_INBOX_sahool-reservation-dispatch-relay-worker.>"]


@pytest.mark.unit
def test_the_learning_worker_may_bind_only_its_own_durables():
    durables = _canonical_durables()
    allowed = set(_allow(_users()["sahool-canonical-execution-learning-worker"], "publish"))
    expected = {"$JS.API.INFO", "$JS.API.STREAM.NAMES", _canonical_worker().DLQ_SUBJECT}
    for d in durables:
        expected |= {
            f"$JS.API.CONSUMER.INFO.{STREAM}.{d}",
            f"$JS.API.CONSUMER.DURABLE.CREATE.{STREAM}.{d}",
            f"$JS.ACK.{STREAM}.{d}.>",
        }
    assert allowed == expected, (
        f"ناقص: {sorted(expected - allowed)}\n زائد: {sorted(allowed - expected)}"
    )


@pytest.mark.unit
def test_the_stream_owner_is_scoped_not_stripped():
    """JETSTREAM-STREAM-TOPOLOGY-OWNED-BY-A-CONSUMER-01: وكيلُ الإشعارات ما يزال يُنشئ الدفق —
    باسمه وحدَه، ومستهلكيه التسعة بصيغتيهم، ولا يحذف ولا يُفرِّغ ولا يُعدّل."""
    from shared import notification_consumers

    allowed = set(_allow(_users()[NOTIFICATION], "publish"))
    assert f"$JS.API.STREAM.CREATE.{notification_consumers.STREAM}" in allowed
    assert {s for s in allowed if s.startswith("$JS.API.STREAM.CREATE.")} == {
        f"$JS.API.STREAM.CREATE.{STREAM}"
    }
    legacy = [name for _, name in notification_consumers.SUBSCRIPTIONS]
    for name in legacy:
        assert f"$JS.API.CONSUMER.DURABLE.CREATE.{STREAM}.{name}" in allowed
        assert (
            f"$JS.API.CONSUMER.CREATE.{STREAM}.{notification_consumers.queue_name(name)}" in allowed
        )
    acks = {s for s in allowed if s.startswith("$JS.ACK.")}
    assert acks == {f"$JS.ACK.{STREAM}.{d}.>" for d in _notification_durables()}
    creates = {s for s in allowed if ".CREATE." in s and not s.startswith("$JS.API.STREAM")}
    assert len(creates) == 2 * len(legacy), f"إنشاءُ مستهلكين خارج التسعة: {sorted(creates)}"
    agent = (ROOT / "agents" / "notification" / "agent.py").read_text(encoding="utf-8")
    assert '"sahool.notification.dead_letter"' in agent
    assert "sahool.notification.dead_letter" in allowed
    for _, name in notification_consumers.SUBSCRIPTIONS:
        cfg = notification_consumers.queue_config("x", name, 1, "")
        assert cfg.deliver_subject.startswith("_INBOX.sahool.notification."), (
            "تسليمُ queue_v1 خرج من `_INBOX.` — راجِع صندوقَ الوكيل"
        )


@pytest.mark.unit
def test_publishers_may_publish_only_their_own_subjects():
    users = _users()
    vegetation = INBOX_CLIENTS["sahool-vegetation-analysis"].read_text(encoding="utf-8")
    assert 'f"sahool.tenant.{tenant_id}.satellite.{field_id}.computed"' in vegetation
    assert _allow(users["sahool-vegetation-analysis"], "publish") == [
        "sahool.tenant.*.satellite.*.computed"
    ]
    migration = (ROOT / "migrations" / "v18_entity_ids_text.sql").read_text(encoding="utf-8")
    assert "'sahool.events.' || p_event_type" in migration
    platform_publish = [
        s for s in _allow(users["sahool-platform"], "publish") if not s.startswith("$")
    ]
    assert platform_publish == ["sahool.events.>"], f"المنصّةُ تنشر خارج أحداثها: {platform_publish}"


@pytest.mark.unit
def test_the_platform_may_only_read_the_topology_its_preflight_checks():
    """W3-01: preflight المنصّة يقرأ الدفقَ والمستهلكين المطلوبين **بأسمائهم** — لا إنشاءَ ولا
    إدارةَ ولا قراءةَ مستهلكٍ آخر. والأسماءُ مُشتقّةٌ من العقد التصريحيّ لا منسوخة."""
    from shared import nats_stream_contract as contract

    allowed = {s for s in _allow(_users()["sahool-platform"], "publish") if s.startswith("$")}
    expected = {f"$JS.API.STREAM.INFO.{contract.STREAM_NAME}"} | {
        f"$JS.API.CONSUMER.INFO.{contract.STREAM_NAME}.{name}"
        for group in contract.REQUIRED_CONSUMERS
        for name in group
    }
    assert allowed == expected, (
        f"ناقص: {sorted(expected - allowed)}\n زائد: {sorted(allowed - expected)}"
    )
    assert contract.STREAM_NAME == STREAM, "اسمُ الدفق في العقد غيرُ اسمه في الإعداد"


@pytest.mark.unit
def test_required_consumers_are_the_names_their_owners_create():
    """أسماءُ `REQUIRED_CONSUMERS` تساوي ما يُنشئه عاملُ التعلّم ووكيلُ الإشعارات فعلاً — وإلّا
    مرّ preflight على اسمٍ لا يُنشئه أحد (أحمرُ دائم) أو نجا مستهلكٌ أُعيدت تسميتُه من الفحص."""
    from shared import nats_stream_contract as contract
    from shared import notification_consumers

    learning = {(d,) for d in _canonical_durables()}
    domain = next(n for s, n in notification_consumers.SUBSCRIPTIONS if s == "sahool.events.>")
    notification = {(domain, notification_consumers.queue_name(domain))}
    assert set(contract.REQUIRED_CONSUMERS) == learning | notification, (
        f"العقد: {sorted(contract.REQUIRED_CONSUMERS)} · المالكون: {sorted(learning | notification)}"
    )


def _expected() -> dict[str, dict[str, set[str]]]:
    """ما **يحقّ** لكلّ هويّة خارج `$JS` — مُشتقٌّ من الشيفرة لا من nats.conf.

    المِسبارُ الحيّ يُقارِن الوسيطَ بهذا لا بالإعداد نفسِه: مِسبارٌ يشتقّ «الممنوع» من nats.conf
    يُثبِت أنّ الوسيطَ يطيع الملفّ — فإن وُسِّع الملفُّ اتّسع المِسبارُ معه وبقي أخضر (مقيس:
    توسيعُ النبات إلى `sahool.events.>` مرّ على النسخة الأولى من هذا الملفّ).
    """
    from shared.marketplace_ecosystem_phase12 import KNOWN_HOOKS

    literals = _phase_worker_literals()

    from shared.runtime_worker_contracts import runtime_event_subject as dotted

    def inbox(name: str) -> set[str]:
        return {f"_INBOX_{name}.>"}

    return {
        "sahool-platform": {"publish": {"sahool.events.>"}, "subscribe": inbox("sahool-platform")},
        "sahool-phase-runtime-outbox-worker": {
            "publish": literals["run_outbox_once"] | {dotted(t) for t in _runtime_event_types()},
            "subscribe": inbox("sahool-phase-runtime-outbox-worker"),
        },
        "sahool-plugin-runtime-worker": {
            "publish": literals["run_plugin_once"] | {dotted(h) for h in KNOWN_HOOKS},
            "subscribe": set(),
        },
        "sahool-model-registry-worker": {
            "publish": literals["run_model_registry_once"],
            "subscribe": set(),
        },
        "sahool-actuator-dispatch-worker": {
            "publish": literals["run_actuator_once"],
            "subscribe": set(),
        },
        "sahool-reservation-dispatch-relay-worker": {
            "publish": {_platform_import("irrigation_dispatch_relay_worker").DLQ_SUBJECT},
            "subscribe": inbox("sahool-reservation-dispatch-relay-worker"),
        },
        "sahool-canonical-execution-learning-worker": {
            "publish": {_canonical_worker().DLQ_SUBJECT},
            "subscribe": inbox("sahool-canonical-execution-learning-worker"),
        },
        NOTIFICATION: {"publish": {"sahool.notification.dead_letter"}, "subscribe": {"_INBOX.>"}},
        "sahool-vegetation-analysis": {
            "publish": {"sahool.tenant.*.satellite.*.computed"},
            "subscribe": inbox("sahool-vegetation-analysis"),
        },
    }


@pytest.mark.unit
def test_every_non_jetstream_permission_is_what_the_code_needs():
    """خارج `$JS` لا زيادةَ ولا نقصان: كلُّ موضوعٍ في nats.conf مُشتقٌّ من شيفرة صاحبه."""
    expected = _expected()
    assert sorted(expected) == sorted(_users())
    for name, user in _users().items():
        for direction in ("publish", "subscribe"):
            actual = {s for s in _allow(user, direction) if not s.startswith("$")}
            assert actual == expected[name][direction], (
                f"{name} {direction}: زائد {sorted(actual - expected[name][direction])} · "
                f"ناقص {sorted(expected[name][direction] - actual)}"
            )


# ══ ② الإثباتُ الحيّ ═════════════════════════════════════════════════════════


def _server_binary() -> str | None:
    return (
        os.getenv("NATS_SERVER_BIN")
        or os.getenv("NOTIFICATION_TEST_NATS_SERVER")
        or shutil.which("nats-server")
    )


def _require_live():
    if not _server_binary() or not shutil.which("openssl"):
        if os.getenv("NATS_LEAST_PRIVILEGE_LIVE_REQUIRED") == "1":
            pytest.fail(
                "NATS_LEAST_PRIVILEGE_LIVE_REQUIRED=1 ولا nats-server/openssl — الإثباتُ الحيّ لم يقع"
            )
        pytest.skip(
            "LIVE PROOF SKIPPED: لا nats-server (NATS_SERVER_BIN/NOTIFICATION_TEST_NATS_SERVER) — "
            "العقدُ الساكن وحدَه قِيس في هذا التشغيل"
        )


def _free_port() -> int:
    with socket.socket() as sock:
        sock.bind(("127.0.0.1", 0))
        return sock.getsockname()[1]


class _Broker:
    def __init__(self, tmp: Path, override: dict[str, str] | None = None):
        self.tmp = tmp
        # Exercise numeric-leading values through the production broker wrapper.
        self.passwords = {str(u["password"])[1:]: secrets.token_hex(16) for u in _users().values()}
        self.passwords.update(override or {})
        self.by_user = {
            name: self.passwords[str(u["password"])[1:]] for name, u in _users().items()
        }
        tls = tmp / "tls"
        tls.mkdir()
        gen = subprocess.run(
            [shutil.which("sh") or "/bin/sh", str(TLS_SCRIPT)],
            env={
                **os.environ,
                "TLS_DIR": str(tls),
                "TLS_CODE": "NATS",
                "TLS_SERVICE_HOST": BROKER,
                "SAHOOL_ENV": "development",
            },
            capture_output=True,
            text=True,
            encoding="utf-8",
        )
        assert gen.returncode == 0, gen.stderr
        self.ca_dir = tls / "ca"
        conf = (
            CONF.read_text(encoding="utf-8")
            .replace('"/etc/nats/tls/', f'"{tls}/server/')
            .replace('"/data/jetstream"', f'"{tmp / "js"}"')
        )
        # بلا كتلة tls يُقلِع الوسيطُ نصّاً — فلا يُحجَب الإقلاع هنا: الشواهدُ أدناه هي التي تحمرّ.
        assert conf.count(str(tls)) == (2 if "\ntls {" in conf else 0), (
            "مسارا الشهادة في nats.conf تغيّرا — حدِّث البديلَ هنا"
        )
        (tmp / "nats.conf").write_text(conf, encoding="utf-8")
        self.log = tmp / "nats.log"
        self.start()

    def start(self) -> None:
        self.port, self.monitor = _free_port(), _free_port()
        self.proc = subprocess.Popen(
            [
                "/bin/sh",
                str(ROOT / "nats" / "start-nats.sh"),
                _server_binary(),
                "-c",
                str(self.tmp / "nats.conf"),
                "-a",
                "127.0.0.1",
                "-p",
                str(self.port),
                "-m",
                str(self.monitor),
            ],
            env={**os.environ, **self.passwords},
            stdout=self.log.open("w", encoding="utf-8"),
            stderr=subprocess.STDOUT,
        )

    def url(self, user: str, password: str | None = None) -> str:
        return f"tls://{user}:{password or self.by_user[user]}@localhost:{self.port}"

    def log_text(self) -> str:
        return self.log.read_text(encoding="utf-8", errors="replace")


async def _until_ready(b: _Broker, seconds: float = 20.0) -> None:
    """Wait for the server. Between choosing a port and binding it another process can take it:
    that one failure starts the server again on a new port; any other fails with its log.
    Each start has the whole time to itself: a loaded runner needed more than 4 s for two."""
    restarts = 0
    until = time.monotonic() + seconds
    while time.monotonic() < until:
        if b.proc.poll() is not None:
            if "address already in use" in b.log_text() and restarts < 3:
                restarts += 1
                b.start()
                until = time.monotonic() + seconds
                continue
            pytest.fail(f"the broker ended with {b.proc.returncode}: {b.log_text()}")
        if "Server is ready" in b.log_text():
            return
        await asyncio.sleep(0.02)
    pytest.fail(f"no broker after {seconds:g} s and {restarts} restarts: {b.log_text()}")


@pytest.fixture
async def broker(tmp_path, monkeypatch):
    _require_live()
    b = _Broker(tmp_path)
    # الآليّةُ نفسُها التي تُسلِّمها compose للعملاء: CA الوسيط مُضافاً إلى مخزن النظام.
    monkeypatch.setenv("SSL_CERT_DIR", f"{b.ca_dir}:/etc/ssl/certs")
    try:
        await _until_ready(b)
        yield b
    finally:
        b.proc.terminate()
        await asyncio.to_thread(b.proc.wait, 5)


@pytest.mark.integration
async def test_live_broker_starts_again_when_another_process_took_its_port(tmp_path, monkeypatch):
    """The port is free when it is chosen and taken when the server binds it (CI, 2026-12-25)."""
    _require_live()
    with socket.socket() as taken:
        taken.bind(("127.0.0.1", 0))
        taken.listen()
        ports = iter([taken.getsockname()[1]])
        real = _free_port
        monkeypatch.setattr(f"{__name__}._free_port", lambda: next(ports, None) or real())
        b = _Broker(tmp_path)
        try:
            await _until_ready(b)
            assert b.port != taken.getsockname()[1]
        finally:
            b.proc.terminate()
            await asyncio.to_thread(b.proc.wait, 5)


class _Client:
    """اتّصالٌ يجمع رفضَ الصلاحيّات الذي يُرسله الوسيطُ (`-ERR Permissions Violation`)."""

    def __init__(self):
        self.violations: list[str] = []

    async def err(self, e):
        text = str(e).lower()
        if "permissions violation" in text:
            self.violations.append(text)

    def denied(self, subject: str) -> bool:
        return any(f'"{subject.lower()}"' in v for v in self.violations)


async def _connect(broker: _Broker, user: str, **kw):
    import nats

    client = _Client()
    # Without TLS on the broker nats-py 2.17 retries for ever, whatever ``connect_timeout`` says.
    # The bound leaves room for its second attempt, 5 s after the first.
    nc = await asyncio.wait_for(
        nats.connect(
            broker.url(user), error_cb=client.err, max_reconnect_attempts=0, connect_timeout=3, **kw
        ),
        10,
    )
    return nc, client


async def _settled(read, done, timeout: float = 5.0):
    """يُعيد ``read()`` حين يصدق ``done`` عليه أو تنقضي المهلة — النشرُ الأساسيّ بلا إقرار.

    ``_publish_nats`` المجمَّد يرسل بـ``nc.publish`` بلا انتظار تخزين، فقراءةُ عدّاد التيّار
    فورَ عودته سباقٌ: مقيسٌ أحمرَ مرّةً في 2026-10-17 (``assert 0 == 1``) ثمّ أخضرَ 10/10 وحدَه.
    فلا يُقرأ العدّاد قبل أن يستقرّ، والمهلةُ حدٌّ لا انتظارٌ ثابت."""
    loop = asyncio.get_running_loop()
    deadline = loop.time() + timeout
    while True:
        value = await read()
        if done(value) or loop.time() >= deadline:
            return value
        await asyncio.sleep(0.02)


def _inbox(user: str) -> dict:
    return {} if user == NOTIFICATION else {"inbox_prefix": f"_INBOX_{user}"}


def _concrete(subject: str) -> str:
    return subject.replace("*", "t1").replace(">", "probe")


@pytest.mark.integration
async def test_live_unauthenticated_and_wrong_password_are_refused(broker):
    import nats

    for url in (f"tls://localhost:{broker.port}", broker.url("sahool-platform", "wrong")):
        with pytest.raises(Exception, match="(?i)authorization violation"):
            await nats.connect(
                url, max_reconnect_attempts=0, allow_reconnect=False, connect_timeout=3
            )
    nc, _ = await _connect(broker, "sahool-platform", **_inbox("sahool-platform"))
    await nc.close()
    # هويّةٌ صحيحة بكلمة مرورِ هويّةٍ أخرى: الاعتمادُ لا يُنقَل بين الخدمات.
    with pytest.raises(Exception, match="(?i)authorization violation"):
        await nats.connect(
            broker.url("sahool-platform", broker.by_user["sahool-vegetation-analysis"]),
            max_reconnect_attempts=0,
            allow_reconnect=False,
            connect_timeout=3,
        )


@pytest.mark.integration
async def test_live_plaintext_is_refused_before_any_credential_is_accepted(broker):
    reader, writer = await asyncio.open_connection("127.0.0.1", broker.port)
    info = json.loads((await reader.readline()).decode().split(" ", 1)[1])
    assert info.get("tls_required") is True, info
    creds = {"user": "sahool-platform", "pass": broker.by_user["sahool-platform"]}
    # `verbose: true` ⇒ اتّصالٌ مقبولٌ يُجيب `+OK` ثمّ `PONG`. المقيسُ (2.14.6 و2.15.0): الوسيطُ
    # يُغلِق المقبسَ فوراً بلا ردٍّ — ينتظر مصافحةَ TLS فيقرأ `CONNECT` بايتاتٍ غيرَ صالحة.
    writer.write(f"CONNECT {json.dumps({**creds, 'verbose': True})}\r\nPING\r\n".encode())
    await writer.drain()
    reply = await asyncio.wait_for(reader.read(512), 5)
    writer.close()
    assert reply == b"", f"الوسيطُ ردّ على اتّصالٍ نصّيّ: {reply!r}"
    assert '"$G/user:sahool-platform"' not in broker.log_text(), "الاعتمادُ النصّيّ قُبِل هويّةً"


@pytest.mark.integration
async def test_live_a_client_that_does_not_trust_the_broker_ca_refuses_to_connect(
    broker, monkeypatch, tmp_path
):
    """التحقّقُ **غيرُ مُتخطّى**: بلا CA الوسيط في الثقة يرفض العميلُ الشهادةَ نفسَها."""
    import nats

    empty = tmp_path / "empty-trust"
    empty.mkdir()
    monkeypatch.setenv("SSL_CERT_DIR", str(empty))
    with pytest.raises(ssl.SSLCertVerificationError):
        await nats.connect(
            broker.url("sahool-platform"),
            max_reconnect_attempts=0,
            allow_reconnect=False,
            connect_timeout=3,
        )
    monkeypatch.setenv("SSL_CERT_DIR", f"{empty}:{broker.ca_dir}")  # قائمةٌ مضافة: الثاني يكفي
    nc, _ = await _connect(broker, "sahool-platform", **_inbox("sahool-platform"))
    await nc.close()
    with pytest.raises(ssl.SSLCertVerificationError):  # والاسمُ مفحوص لا الشهادةُ وحدها
        await nats.connect(
            broker.url("sahool-platform"),
            tls_hostname="impostor.example",
            max_reconnect_attempts=0,
            allow_reconnect=False,
            connect_timeout=3,
        )


def _pub_probes() -> tuple[dict[str, set[str]], dict[str, set[str]]]:
    """الموجبُ: ما يحقّ لكلّ هويّة (من الشيفرة). السالبُ: ما يحقّ لغيرها وما ليس لأحد."""
    expected = _expected()
    own = {n: {_concrete(s) for s in e["publish"]} for n, e in expected.items()}
    everyone = set().union(*own.values()) | {
        "sahool.events.forged",
        "sahool.anything",
        "other.subject",
    }
    return {n: everyone - own[n] for n in expected}, own


@pytest.mark.integration
async def test_live_each_identity_publishes_its_own_subjects_and_is_refused_everyone_elses(broker):
    forbidden, own = _pub_probes()
    expected = _expected()

    def rightful(user: str, subject: str) -> bool:
        return any(_matches(p, subject) for p in expected[user]["publish"])

    for user in _users():
        nc, client = await _connect(broker, user, **_inbox(user))
        try:
            for subject in sorted(own[user]):
                await nc.publish(subject, b"{}")
            probes = sorted(s for s in forbidden[user] if not rightful(user, s))
            for subject in probes:
                await nc.publish(subject, b"forged")
            await nc.flush(timeout=3)
            await asyncio.sleep(0.2)
            leaked = [s for s in own[user] if client.denied(s)]
            assert not leaked, f"{user}: رُفِض ما هو له: {leaked}"
            accepted = [s for s in probes if not client.denied(s)]
            assert not accepted, f"{user}: نُشِر ما ليس له: {accepted}"
        finally:
            await nc.close()


@pytest.mark.integration
async def test_live_subscriptions_are_confined_and_inboxes_are_private(broker):
    users = _users()
    expected = _expected()
    for user in users:
        nc, client = await _connect(broker, user, **_inbox(user))
        try:
            mine = sorted(expected[user]["subscribe"])
            others_inboxes = [f"_INBOX_{o}.>" for o in users if o != user]
            probes = [">", "sahool.>", "sahool.events.>", *others_inboxes]
            if user != NOTIFICATION:
                probes.append("_INBOX.>")
            probes = [p for p in probes if p not in mine]
            for subject in [*mine, *probes]:
                await nc.subscribe(subject)
            await nc.flush(timeout=3)
            await asyncio.sleep(0.2)
            assert not [s for s in mine if client.denied(s)], f"{user}: رُفِض اشتراكٌ هو له"
            assert all(client.denied(p) for p in probes), (
                f"{user}: قُبِل اشتراكٌ ليس له: {[p for p in probes if not client.denied(p)]}"
            )
        finally:
            await nc.close()


@pytest.mark.integration
async def test_live_jetstream_path_works_end_to_end_with_the_real_client_code(broker):
    """الدفقُ يُنشئه مالكُه، والناشرُ المُقِرّ يأخذ PubAck، والمستهلكون الحقيقيّون يستلمون ويُقِرّون."""
    from nats.js.api import ConsumerConfig, StreamConfig

    from shared import notification_consumers
    from shared.broker_url import make_jetstream_publisher

    agent, agent_client = await _connect(broker, NOTIFICATION)
    platform, platform_client = await _connect(
        broker, "sahool-platform", **_inbox("sahool-platform")
    )
    worker_nc, worker_client = await _connect(
        broker,
        "sahool-canonical-execution-learning-worker",
        **_inbox("sahool-canonical-execution-learning-worker"),
    )
    try:
        js = agent.jetstream()
        # كما يفعل `_ensure_subscriptions` في وضع legacy: الدفقُ ثمّ المستهلكون التسعة.
        await js.add_stream(StreamConfig(name=STREAM, subjects=["sahool.>"]))
        subs = {}
        for subject, durable in notification_consumers.SUBSCRIPTIONS:
            subs[durable] = await js.subscribe(
                subject,
                durable=durable,
                manual_ack=True,
                config=ConsumerConfig(ack_wait=120, max_deliver=-1),
            )
        # عاملُ التعلّم بدالّته الحقيقيّة.
        worker = _canonical_worker()
        received: asyncio.Queue = asyncio.Queue()

        async def on_message(msg):
            await msg.ack()
            await received.put(msg.subject)

        bound = await worker.subscribe_subjects(
            worker_nc.jetstream(), durable_base=_canonical_base(), callback=on_message
        )
        assert sorted(bound.values()) == sorted(_canonical_durables())
        # الناشرُ المُقِرّ للمنصّة بعينه (make_jetstream_publisher) ⇒ PubAck وإلّا يرفع.
        publish = make_jetstream_publisher(platform)
        await publish("sahool.events.irrigation.execution.completed", b'{"tenant_id": "t1"}')
        assert (
            await asyncio.wait_for(received.get(), 5)
            == "sahool.events.irrigation.execution.completed"
        )
        msg = await subs["notif_domain_events"].next_msg(timeout=5)
        await msg.ack_sync()
        await js.publish("sahool.notification.dead_letter", b"{}")  # الرسالةُ الميتة
        info = await js.consumer_info(STREAM, "notif_domain_events")
        assert info.ack_floor.stream_seq >= 1, "الإقرارُ لم يبلغ الوسيط"
        for client in (agent_client, platform_client, worker_client):
            assert not client.violations, client.violations
        # النبات: PubAck على موضوعه.
        veg, veg_client = await _connect(
            broker, "sahool-vegetation-analysis", **_inbox("sahool-vegetation-analysis")
        )
        ack = await veg.jetstream().publish("sahool.tenant.t1.satellite.f1.computed", b"{}")
        assert ack.seq > 0 and not veg_client.violations
        await veg.close()
    finally:
        for nc in (agent, platform, worker_nc):
            await nc.close()


@pytest.mark.integration
async def test_live_learning_worker_waits_for_previous_instance_without_replaying_acked_events(
    broker,
):
    """A replacement waits for the old owner's release and keeps every durable's checkpoint."""
    from nats.js.api import StreamConfig

    worker = _canonical_worker()
    user = "sahool-canonical-execution-learning-worker"
    owner, owner_client = await _connect(broker, user, **_inbox(user))
    replacement, replacement_client = await _connect(broker, user, **_inbox(user))
    agent, agent_client = await _connect(broker, NOTIFICATION)
    publisher, publisher_client = await _connect(
        broker, "sahool-platform", **_inbox("sahool-platform")
    )
    old_received: asyncio.Queue = asyncio.Queue()
    new_received: asyncio.Queue = asyncio.Queue()
    replacing = None

    async def ack_to(queue, msg):
        await msg.ack_sync(timeout=3)
        await queue.put((msg.subject, msg.data))

    async def old_callback(msg):
        await ack_to(old_received, msg)

    async def new_callback(msg):
        await ack_to(new_received, msg)

    try:
        await agent.jetstream().add_stream(StreamConfig(name=STREAM, subjects=["sahool.>"]))
        bound = await worker.subscribe_subjects(
            owner.jetstream(), durable_base=_canonical_base(), callback=old_callback
        )
        before = {}
        for subject, durable in bound.items():
            await publisher.jetstream().publish(subject, b"already-acked")
            assert await asyncio.wait_for(old_received.get(), 3) == (subject, b"already-acked")
            info = await owner.jetstream().consumer_info(STREAM, durable)
            before[durable] = (
                info.config.deliver_subject,
                info.ack_floor.stream_seq,
                info.ack_floor.consumer_seq,
            )

        replacing = asyncio.create_task(
            worker.subscribe_subjects(
                replacement.jetstream(), durable_base=_canonical_base(), callback=new_callback
            )
        )
        # The old consumers are demonstrably bound; a replacement must remain pending,
        # not crash or steal the delivery subjects before their owner releases them.
        await asyncio.sleep(0.1)
        if replacing.done():
            await replacing
            pytest.fail("replacement bound while the old instance still owns its durables")
        for durable, checkpoint in before.items():
            info = await owner.jetstream().consumer_info(STREAM, durable)
            assert (
                info.push_bound
                and (
                    info.config.deliver_subject,
                    info.ack_floor.stream_seq,
                    info.ack_floor.consumer_seq,
                )
                == checkpoint
            )

        await owner.drain()
        assert await asyncio.wait_for(replacing, 5) == bound
        for subject, durable in bound.items():
            info = await replacement.jetstream().consumer_info(STREAM, durable)
            assert (
                info.config.deliver_subject,
                info.ack_floor.stream_seq,
                info.ack_floor.consumer_seq,
            ) == before[durable]
            await publisher.jetstream().publish(subject, b"after-handoff")
            assert await asyncio.wait_for(new_received.get(), 3) == (subject, b"after-handoff")
        assert new_received.empty(), "an acknowledged event was replayed during handoff"
        assert not any(
            c.violations for c in (owner_client, replacement_client, agent_client, publisher_client)
        )
    finally:
        if replacing is not None and not replacing.done():
            replacing.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await replacing
        for nc in (owner, replacement, agent, publisher):
            if not nc.is_closed:
                await nc.close()


@pytest.mark.integration
@pytest.mark.parametrize("blocked_index", [0, 1, 2])
@pytest.mark.parametrize("stop_mode", ["timeout", "cancel"])
async def test_live_learning_handoff_failure_releases_only_partial_subscriptions(
    broker, blocked_index, stop_mode
):
    """No failed attempt retains a binding, deletes a checkpoint, or evicts the old owner."""
    from nats.js.api import StreamConfig
    from nats.js.errors import NotFoundError

    worker = _canonical_worker()
    user = "sahool-canonical-execution-learning-worker"
    owner, _ = await _connect(broker, user, **_inbox(user))
    replacement, _ = await _connect(broker, user, **_inbox(user))
    agent, _ = await _connect(broker, NOTIFICATION)
    publisher, _ = await _connect(broker, "sahool-platform", **_inbox("sahool-platform"))
    old_received: asyncio.Queue = asyncio.Queue()
    replacing = None

    async def on_message(msg):
        await msg.ack_sync(timeout=3)
        await old_received.put(msg.data)

    try:
        await agent.jetstream().add_stream(StreamConfig(name=STREAM, subjects=["sahool.>"]))
        subject = worker.SUBJECTS[blocked_index]
        durable = worker.durable_for_subject(_canonical_base(), subject)
        await owner.jetstream().subscribe(subject, durable=durable, cb=on_message, manual_ack=True)
        await owner.flush()
        original = await owner.jetstream().consumer_info(STREAM, durable)

        replacing = asyncio.create_task(
            worker.subscribe_subjects(
                replacement.jetstream(),
                durable_base=_canonical_base(),
                callback=on_message,
                handoff_timeout=0.4 if stop_mode == "timeout" else 5,
            )
        )
        if blocked_index:
            prior = worker.durable_for_subject(
                _canonical_base(), worker.SUBJECTS[blocked_index - 1]
            )

            async def acquired_partial():
                try:
                    return (await replacement.jetstream().consumer_info(STREAM, prior)).push_bound
                except NotFoundError:
                    return False

            assert await _settled(acquired_partial, bool, timeout=0.3)
        else:
            await asyncio.sleep(0.05)
        assert not replacing.done(), "a busy durable must enter a bounded wait"
        if stop_mode == "cancel":
            replacing.cancel()
            with pytest.raises(asyncio.CancelledError):
                await replacing
        else:
            with pytest.raises(TimeoutError):
                await asyncio.wait_for(replacing, 2)
            assert not replacing.cancelled(), "only the test's outer deadline stopped the wait"

        await replacement.flush()
        for earlier in worker.SUBJECTS[:blocked_index]:
            earlier_durable = worker.durable_for_subject(_canonical_base(), earlier)
            info = await _settled(
                lambda durable=earlier_durable: replacement.jetstream().consumer_info(
                    STREAM, durable
                ),
                lambda info: not info.push_bound,
            )
            assert not info.push_bound, "a partial subscription survived its failed startup"
        current = await owner.jetstream().consumer_info(STREAM, durable)
        assert current.push_bound
        assert current.config.deliver_subject == original.config.deliver_subject
        for later in worker.SUBJECTS[blocked_index + 1 :]:
            with pytest.raises(NotFoundError):
                await replacement.jetstream().consumer_info(
                    STREAM, worker.durable_for_subject(_canonical_base(), later)
                )
        await publisher.jetstream().publish(subject, b"old-owner-still-works")
        assert await asyncio.wait_for(old_received.get(), 3) == b"old-owner-still-works"
    finally:
        if replacing is not None and not replacing.done():
            replacing.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await replacing
        for nc in (owner, replacement, agent, publisher):
            if not nc.is_closed:
                await nc.close()


@pytest.mark.integration
@pytest.mark.parametrize("handoff_result", ["release", "timeout", "cancel"])
async def test_live_learning_handoff_waits_before_retargeting_a_bound_legacy_inbox(
    broker, handoff_result
):
    """A legacy consumer's delivery target changes only after its old owner releases it."""
    from nats.js.api import StreamConfig

    worker = _canonical_worker()
    user = "sahool-canonical-execution-learning-worker"
    owner, _ = await _connect(broker, user, **_inbox(user))
    replacement, replacement_client = await _connect(broker, user, **_inbox(user))
    agent, _ = await _connect(broker, NOTIFICATION)
    publisher, _ = await _connect(broker, "sahool-platform", **_inbox("sahool-platform"))
    received: asyncio.Queue = asyncio.Queue()
    retargeting = None

    async def callback(msg):
        await msg.ack_sync(timeout=3)
        await received.put(msg.data)

    try:
        await agent.jetstream().add_stream(StreamConfig(name=STREAM, subjects=["sahool.>"]))
        bound = await worker.subscribe_subjects(
            owner.jetstream(), durable_base=_canonical_base(), callback=callback
        )
        subject = worker.SUBJECTS[1]
        durable = bound[subject]
        await publisher.jetstream().publish(subject, b"before-legacy-handoff")
        assert await asyncio.wait_for(received.get(), 3) == b"before-legacy-handoff"
        await owner.drain()
        js = replacement.jetstream()
        info = await js.consumer_info(STREAM, durable)
        checkpoint = (info.ack_floor.stream_seq, info.ack_floor.consumer_seq)
        legacy_inbox = "_INBOX.legacy_canonical_handoff"
        info.config.deliver_subject = legacy_inbox
        info.config.name = None
        await js.add_consumer(STREAM, config=info.config)
        # Notification's existing inbox ACL lets the fixture represent the previous
        # legacy owner without granting the learning worker a broader permission.
        old_interest = await agent.subscribe(legacy_inbox)
        await agent.flush()
        retargeting = asyncio.create_task(
            worker.retarget_foreign_deliveries(
                replacement,
                js,
                durable_base=_canonical_base(),
                handoff_timeout=0.4 if handoff_result == "timeout" else 5,
            )
        )
        await asyncio.sleep(0.1)
        if retargeting.done():
            await retargeting
            pytest.fail("retargeted a consumer before its existing owner released it")
        info = await js.consumer_info(STREAM, durable)
        assert info.push_bound and info.config.deliver_subject == legacy_inbox
        assert (info.ack_floor.stream_seq, info.ack_floor.consumer_seq) == checkpoint
        if handoff_result != "release":
            if handoff_result == "cancel":
                retargeting.cancel()
                with pytest.raises(asyncio.CancelledError):
                    await retargeting
            else:
                with pytest.raises(TimeoutError):
                    await asyncio.wait_for(retargeting, 2)
                assert not retargeting.cancelled(), (
                    "only the test's outer deadline stopped the wait"
                )
            info = await js.consumer_info(STREAM, durable)
            assert info.push_bound and info.config.deliver_subject == legacy_inbox
            assert (info.ack_floor.stream_seq, info.ack_floor.consumer_seq) == checkpoint
            return
        await old_interest.drain()
        assert await asyncio.wait_for(retargeting, 5) == [durable]
        info = await js.consumer_info(STREAM, durable)
        assert info.config.deliver_subject.startswith(f"{worker.INBOX_PREFIX}.")
        assert (info.ack_floor.stream_seq, info.ack_floor.consumer_seq) == checkpoint
        await worker.subscribe_subjects(js, durable_base=_canonical_base(), callback=callback)
        await publisher.jetstream().publish(subject, b"after-legacy-handoff")
        assert await asyncio.wait_for(received.get(), 3) == b"after-legacy-handoff"
        assert received.empty() and not replacement_client.violations
    finally:
        if retargeting is not None and not retargeting.done():
            retargeting.cancel()
            with contextlib.suppress(asyncio.CancelledError):
                await retargeting
        for nc in (owner, replacement, agent, publisher):
            if not nc.is_closed:
                await nc.close()


@pytest.mark.integration
async def test_live_learning_worker_takes_over_durables_created_before_identities(broker):
    """الترقيةُ على مخزنٍ محفوظ: مستهلكو العامل أُنشئوا بتسليمٍ إلى ``_INBOX.<nuid>``.

    **مقيس:** بلا النقل يعود ``js.subscribe`` بلا استثناء، والوسيطُ يسجّل Subscription Violation،
    والعاملُ خاملٌ وفحصُ صحّته أخضر. ``retarget_foreign_deliveries`` ينقل التسليمَ إلى صندوقه
    **ويحفظ أرضيّةَ الإقرار** — ثمّ يستلم العاملُ الجديد."""
    from nats.js.api import ConsumerConfig, StreamConfig

    worker = _canonical_worker()
    user = "sahool-canonical-execution-learning-worker"
    agent, _ = await _connect(broker, NOTIFICATION)
    await agent.jetstream().add_stream(StreamConfig(name=STREAM, subjects=["sahool.>"]))
    platform, _ = await _connect(broker, "sahool-platform", **_inbox("sahool-platform"))
    nc, client = await _connect(broker, user, **_inbox(user))
    try:
        js = nc.jetstream()
        for subject in worker.SUBJECTS:  # كما أنشأها مكدّسُ ما قبل الهويّات
            await js.add_consumer(
                STREAM,
                config=ConsumerConfig(
                    durable_name=worker.durable_for_subject(_canonical_base(), subject),
                    deliver_subject=f"_INBOX.legacy{abs(hash(subject)) % 10_000}",
                    filter_subject=subject,
                    ack_policy="explicit",
                ),
            )
        subject = worker.SUBJECTS[1]
        durable = worker.durable_for_subject(_canonical_base(), subject)
        await platform.jetstream().publish(subject, b"{}")
        moved = await worker.retarget_foreign_deliveries(nc, js, durable_base=_canonical_base())
        assert sorted(moved) == sorted(_canonical_durables())
        info = await js.consumer_info(STREAM, durable)
        assert info.config.deliver_subject.startswith(f"_INBOX_{user}.")
        assert (
            await worker.retarget_foreign_deliveries(nc, js, durable_base=_canonical_base()) == []
        )
        got: asyncio.Queue = asyncio.Queue()

        async def on_message(msg):
            await msg.ack()
            await got.put(msg.subject)

        await worker.subscribe_subjects(js, durable_base=_canonical_base(), callback=on_message)
        assert await asyncio.wait_for(got.get(), 5) == subject, "لم يُسلَّم ما نُشِر قبل النقل"
        await nc.flush()
        await asyncio.sleep(0.2)
        assert not client.violations, client.violations
    finally:
        for c in (agent, platform, nc):
            await c.close()


@pytest.mark.integration
async def test_live_nobody_can_destroy_or_read_around_the_stream(broker):
    """المالكُ لا يحذف ولا يُفرِّغ، وغيرُ المالك لا يُنشئ مستهلكاً يقرأ الدفقَ من حوله."""
    from nats.js.api import StreamConfig

    agent, agent_client = await _connect(broker, NOTIFICATION)
    js = agent.jetstream()
    await js.add_stream(StreamConfig(name=STREAM, subjects=["sahool.>"]))
    try:
        for attempt in (
            js.delete_stream(STREAM),
            js.purge_stream(STREAM),
            js.update_stream(StreamConfig(name=STREAM, subjects=[">"])),
        ):
            with pytest.raises(Exception):  # noqa: B017 — طلبٌ مرفوضٌ يعود مهلةً لا ردّاً
                await asyncio.wait_for(attempt, 3)
        assert agent_client.denied(f"$JS.API.STREAM.DELETE.{STREAM}")
        assert agent_client.denied(f"$JS.API.STREAM.PURGE.{STREAM}")
        assert (await js.stream_info(STREAM)).config.subjects == ["sahool.>"]
        for user in ("sahool-vegetation-analysis", "sahool-canonical-execution-learning-worker"):
            nc, client = await _connect(broker, user, **_inbox(user))
            try:
                with pytest.raises(Exception):  # noqa: B017
                    await nc.jetstream().add_consumer(
                        STREAM,
                        durable_name="eavesdrop",
                        deliver_subject=f"_INBOX_{user}.x",
                        timeout=2,
                    )
                assert client.denied(f"$JS.API.CONSUMER.DURABLE.CREATE.{STREAM}.eavesdrop")
            finally:
                await nc.close()
    finally:
        await agent.close()


@pytest.mark.integration
async def test_live_frozen_phase_worker_publishes_its_subject_and_a_refusal_is_raised(
    broker, monkeypatch
):
    """``_publish_nats`` الحقيقيّ (مجمَّدٌ خلف GATE-01): موضوعُه يُخزَّن، وموضوعُ غيره يُرفَض
    **باستثناءٍ** يحمل كلامَ الخادم، فلا يُوسَم منشوراً ما لم يُقبَل."""
    from nats.js.api import StreamConfig

    workers = _platform_import("api.phase_runtime_workers")
    agent, _ = await _connect(broker, NOTIFICATION)
    js = agent.jetstream()
    await js.add_stream(StreamConfig(name=STREAM, subjects=["sahool.>"]))
    try:
        monkeypatch.setenv("NATS_URL", broker.url("sahool-actuator-dispatch-worker"))

        async def stored() -> int:
            return (await js.stream_info(STREAM)).state.messages

        await workers._publish_nats("sahool.actuator.dispatch.requested", {"command_id": "c1"})
        assert await _settled(stored, lambda n: n >= 1) == 1
        with pytest.raises(RuntimeError, match="nats_refused_event: .*violation"):
            await workers._publish_nats("sahool.events.forged", {"event_id": "x"})
        violation = 'Publish Violation - Subject "sahool.events.forged"'
        # الرفضُ يُسجَّل قبل أيّ تخزين؛ فبعد ظهوره يكون عدُّ الرسائل نهائيّاً لا عابراً.
        assert violation in await _settled(
            lambda: asyncio.sleep(0, broker.log_text()), lambda t: violation in t
        )
        assert await stored() == 1, "الموضوعُ الممنوع خُزِّن"
    finally:
        await agent.close()


@pytest.mark.integration
async def test_live_conn04_phase_worker_publish_reaches_a_consumer_bound_to_sahool_events(
    broker, monkeypatch
):
    """CONN-04 حيّاً: ``_publish_nats`` الحقيقيّ بهويّة كلّ عامل، وبالموضوع الذي تحسبه شيفرتُه،
    يصل إلى مستهلكٍ JetStream دائمٍ مربوطٍ بـ``sahool.events.>`` (``notif_domain_events``)."""
    from nats.js.api import ConsumerConfig, StreamConfig

    workers = _platform_import("api.phase_runtime_workers")
    subjects = _phase_worker_event_subjects()
    agent, agent_client = await _connect(broker, NOTIFICATION)
    js = agent.jetstream()
    await js.add_stream(StreamConfig(name=STREAM, subjects=["sahool.>"]))
    try:
        sub = await js.subscribe(
            "sahool.events.>",
            durable="notif_domain_events",
            manual_ack=True,
            config=ConsumerConfig(ack_wait=120, max_deliver=-1),
        )
        for fn, identity in (
            ("run_outbox_once", "sahool-phase-runtime-outbox-worker"),
            ("run_plugin_once", "sahool-plugin-runtime-worker"),
        ):
            monkeypatch.setenv("NATS_URL", broker.url(identity))
            for subject in sorted(subjects[fn].values()):
                await workers._publish_nats(subject, {"event_id": subject})
                msg = await sub.next_msg(timeout=5)
                await msg.ack()
                assert msg.subject == subject, (fn, msg.subject, subject)
        assert not agent_client.violations, agent_client.violations
        assert "Publish Violation" not in broker.log_text()
    finally:
        await agent.close()


@pytest.mark.integration
async def test_live_platform_preflight_under_its_own_identity_fails_closed_then_passes(broker):
    """W3-01: preflight المنصّة بهويّتها الحقيقيّة — يفشل مغلقاً بلا دفق ثمّ بلا مستهلكين، ويمرّ
    حين يُنشئ المالكُ الدفقَ **من العقد التصريحيّ** ويربط المستهلكون أنفسَهم؛ وكلُّ ذلك بلا خرقِ
    صلاحيّةٍ واحد، والمنصّةُ لا تستطيع إنشاءَ الدفق بنفسها."""
    from shared import nats_stream_contract as contract

    platform, platform_client = await _connect(
        broker, "sahool-platform", **_inbox("sahool-platform")
    )
    agent, agent_client = await _connect(broker, NOTIFICATION)
    worker_nc, worker_client = await _connect(
        broker,
        "sahool-canonical-execution-learning-worker",
        **_inbox("sahool-canonical-execution-learning-worker"),
    )
    url = broker.url("sahool-platform")
    try:
        out = await contract.run_preflight(platform, flag=True, url=url)
        assert out["status"] == "failed" and not out["stream"]["exists"], out
        assert out["credentials"] == {
            "url_present": True,
            "user_present": True,
            "password_present": True,
            "tls": True,
        }, out
        assert broker.by_user["sahool-platform"] not in json.dumps(out), "كلمةُ المرور تسرّبت"
        # المنصّة لا تُنشئ الدفق: ذاك للمالك وحدَه.
        with pytest.raises(Exception):  # noqa: B017 — طلبٌ مرفوضٌ يعود مهلةً لا ردّاً
            await asyncio.wait_for(platform.jetstream().add_stream(contract.stream_config()), 3)
        assert platform_client.denied(f"$JS.API.STREAM.CREATE.{STREAM}"), "إنشاءٌ لم يُرفَض"
        platform_client.violations.clear()

        created = await contract.ensure_stream(agent.jetstream(), apply=True)
        assert created["action"] == "created", created
        out = await contract.run_preflight(platform, flag=True, url=url)
        assert out["stream"]["exists"] and out["stream"]["drift"] == [], out
        assert out["status"] == "failed", f"المستهلكون غائبون والفحصُ مرّ: {out}"

        worker = _canonical_worker()

        async def on_message(msg):
            await msg.ack()

        await worker.subscribe_subjects(
            worker_nc.jetstream(), durable_base=_canonical_base(), callback=on_message
        )
        await agent.jetstream().subscribe(
            "sahool.events.>", durable="notif_domain_events", manual_ack=True
        )
        out = await contract.run_preflight(platform, flag=True, url=url)
        assert out["status"] == "passed", out
        # الفحصُ نفسُه لم يطلب ما لا تملكه هويّتُه.
        for client in (platform_client, agent_client, worker_client):
            assert not client.violations, client.violations
        again = await contract.ensure_stream(agent.jetstream(), apply=True)
        assert again == {"stream": STREAM, "exists": True, "action": "none", "drift": []}, again
    finally:
        for nc in (platform, agent, worker_nc):
            await nc.close()


@pytest.mark.integration
async def test_live_outbox_replay_after_puback_is_deduplicated_by_the_declared_stream(broker):
    """W3-01 (no-duplicate side effects, broker half): the outbox relay re-publishes a row whose
    PubAck arrived but whose ``sent`` mark rolled back. On the stream created from the
    declaration, with the platform's own identity and publisher, the replay (same
    ``Nats-Msg-Id`` = ``event_id``) is acknowledged as a duplicate, stored once, and delivered
    to the consumer once. This file runs on a real nats-server in CI
    (notification-rollout.yml), so dropping the header or the duplicate window turns it red
    there; the database half lives in ``test_nats_outbox_staging_enablement_live.py``."""
    from shared import nats_stream_contract as contract
    from shared.broker_url import make_jetstream_publisher

    agent, agent_client = await _connect(broker, NOTIFICATION)
    platform, platform_client = await _connect(
        broker, "sahool-platform", **_inbox("sahool-platform")
    )
    try:
        created = await contract.ensure_stream(agent.jetstream(), apply=True)
        assert created["action"] == "created", created
        sub = await agent.jetstream().subscribe(
            "sahool.events.>", durable="notif_domain_events", manual_ack=True
        )
        publish = make_jetstream_publisher(platform)
        event_id = str(uuid.uuid4())
        subject = "sahool.events.season.closed"
        await publish(subject, b'{"tenant_id": "t1"}', msg_id=event_id)
        # The replay must still succeed (a duplicate PubAck is a stored message, so the relay
        # may mark the row sent) — and must not be stored a second time.
        await publish(subject, b'{"tenant_id": "t1"}', msg_id=event_id)
        info = await agent.jetstream().stream_info(STREAM)
        assert info.state.messages == 1, f"stream holds {info.state.messages} copies, want 1"
        msg = await sub.next_msg(timeout=5)
        await msg.ack_sync()
        with pytest.raises(Exception) as second:  # noqa: B017 — nats-py raises its TimeoutError
            await sub.next_msg(timeout=1)
        assert "Timeout" in type(second.value).__name__, f"second delivery: {second.value!r}"
        for client in (agent_client, platform_client):
            assert not client.violations, client.violations
    finally:
        for nc in (agent, platform):
            await nc.close()


@pytest.mark.integration
async def test_live_queue_v1_provisioning_and_binding_work_under_the_scoped_identity(broker):
    """مسارُ ``queue_v1``: خطوةُ المشغِّل (``build_plan``/``apply_plan``) بهويّة الوكيل، ثمّ الربط."""
    from nats.js.api import ConsumerConfig, StreamConfig

    from shared import notification_consumers as consumers

    agent, client = await _connect(broker, NOTIFICATION)
    try:
        v = agent.connected_server_version
        if (v.major, v.minor) < (2, 15):
            pytest.skip(
                f"apply_plan يشترط nats-server ≥ 2.15 (هذا {v.major}.{v.minor}) — قِس بـ2.15"
            )
        if "allow_msg_ttl" not in getattr(StreamConfig, "__dataclass_fields__", {}):
            pytest.skip("validate_stream يشترط nats-py ≥ 2.16 (تثبيتُ الوكيل) — هذا العميلُ أقدم")
        js = agent.jetstream()
        await js.add_stream(StreamConfig(name=STREAM, subjects=["sahool.>"]))
        for subject, durable in consumers.SUBSCRIPTIONS:
            await js.subscribe(
                subject,
                durable=durable,
                manual_ack=True,
                config=ConsumerConfig(ack_wait=120, max_deliver=-1),
            )
        plan = await consumers.build_plan(js)
        names = await consumers.apply_plan(agent, plan)
        subject, legacy = (
            dict((d, s) for s, d in consumers.SUBSCRIPTIONS)["notif_domain_events"],
            "notif_domain_events",
        )
        info = await js.consumer_info(STREAM, consumers.queue_name(legacy))
        consumers.validate_queue(info.config, subject, legacy)
        sub = await js.subscribe_bind(
            stream=STREAM,
            consumer=consumers.queue_name(legacy),
            config=info.config,
            manual_ack=True,
        )
        # الناشرُ هو صاحبُ الموضوع (المنصّة) — الوكيلُ لا ينشر أحداثَ النطاق، ورفضُه مقيسٌ أعلاه.
        platform, _ = await _connect(broker, "sahool-platform", **_inbox("sahool-platform"))
        await platform.jetstream().publish("sahool.events.task.assigned", b'{"x": 1}')
        await platform.close()
        msg = await sub.next_msg(timeout=5)
        await msg.ack_sync()
        assert len(names) == len(consumers.SUBSCRIPTIONS) and not client.violations, (
            client.violations
        )
    finally:
        with contextlib.suppress(Exception):
            await agent.close()


@pytest.mark.integration
async def test_live_numeric_looking_password_authenticates(tmp_path, monkeypatch):
    _require_live()
    b = _Broker(tmp_path, override={"NATS_VEGETATION_PASSWORD": "3e0f9c2b7a"})
    monkeypatch.setenv("SSL_CERT_DIR", f"{b.ca_dir}:/etc/ssl/certs")
    try:
        for _ in range(200):
            assert b.proc.poll() is None, "broker failed to start"
            if "Server is ready" in b.log_text():
                break
            await asyncio.sleep(0.02)
        else:
            pytest.fail("broker readiness timed out")
        nc, _ = await _connect(
            b, "sahool-vegetation-analysis", **_inbox("sahool-vegetation-analysis")
        )
        await nc.close()
    finally:
        b.proc.terminate()
        await asyncio.to_thread(b.proc.wait, 5)


@pytest.mark.integration
async def test_live_monitoring_shows_tls_and_the_authenticated_identity(broker):
    nc, _ = await _connect(broker, "sahool-platform", **_inbox("sahool-platform"))
    try:
        body = await asyncio.to_thread(
            lambda: urllib.request.urlopen(
                f"http://127.0.0.1:{broker.monitor}/connz?auth=1", timeout=3
            ).read()
        )
        conns = json.loads(body)["connections"]
        assert conns and all(c.get("tls_version") for c in conns), conns
        assert {c.get("authorized_user") for c in conns} == {"sahool-platform"}
    finally:
        await nc.close()


OUTBOX = "sahool-phase-runtime-outbox-worker"
OUTBOX_SUBJECT = "sahool.events.phase9.execution_plan.created"


@pytest.mark.integration
async def test_live_the_outbox_worker_waits_for_the_streams_answer(broker, monkeypatch):
    """With its own credential: stored means stored in ``sahool``, a second sending of one event is
    not a second event, and without that answer the call fails."""
    from nats.js.api import StreamConfig

    workers = _platform_import("api.phase_runtime_workers")
    monkeypatch.setenv("NATS_URL", broker.url(OUTBOX))

    async def send(**kw):
        await workers._publish_nats(
            OUTBOX_SUBJECT, {"n": 1} | kw, msg_id="evt_1", one_try=True, stored=True
        )

    agent, _ = await _connect(broker, NOTIFICATION)
    owner = agent.jetstream()
    try:
        with pytest.raises(workers.EventNotStoredError, match="nats_no_stream_answered"):
            await send()
        await owner.add_stream(StreamConfig(name=STREAM, subjects=["sahool.>"], max_msg_size=2048))
        await send()
        await send()
        assert (await owner.stream_info(STREAM)).state.messages == 1
        with pytest.raises(workers.EventRefusedError, match="nats_stream_refused_event: 400"):
            await send(large="x" * 4096)
        assert (await owner.stream_info(STREAM)).state.messages == 1
    finally:
        await agent.close()


@pytest.mark.integration
async def test_live_nobody_else_reads_or_writes_the_outbox_workers_answers(broker):
    """A forged answer would mark an event published that nobody stored; a read one shows what the
    worker sends. And the worker itself reads its answers and nothing else."""
    theirs = f"_INBOX_{OUTBOX}.answer"
    nc, worker = await _connect(broker, OUTBOX, **_inbox(OUTBOX))
    got = []

    async def keep(msg):
        got.append(msg.data)

    try:
        await nc.subscribe(f"_INBOX_{OUTBOX}.>", cb=keep)
        # A ``*`` inside a word is a letter, not a wildcard, and newer clients refuse to send it.
        wider = ("_INBOX.>", "*.>", "_INBOX_sahool-platform.>", "*.answer", "$JS.>", ">")
        for subject in (*wider, "sahool.events.>", OUTBOX_SUBJECT):
            await nc.subscribe(subject, cb=keep)
        await nc.flush()
        await asyncio.sleep(0.2)
        assert not worker.denied(f"_INBOX_{OUTBOX}.>")
        for subject in (*wider, "sahool.events.>", OUTBOX_SUBJECT):
            assert worker.denied(subject), f"the worker may read {subject}"
        for user in sorted(set(_users()) - {OUTBOX}):
            other, client = await _connect(broker, user, **_inbox(user))
            try:
                await other.publish(theirs, b"forged by " + user.encode())
                for subject in (theirs, f"_INBOX_{OUTBOX}.>", "*.answer"):
                    await other.subscribe(subject)
                await other.flush()
                await asyncio.sleep(0.1)
                assert client.denied(theirs), f"{user} may use the worker's inbox"
                for subject in (f"_INBOX_{OUTBOX}.>", "*.answer"):
                    assert client.denied(subject), f"{user} may read {subject}"
                said = [v for v in client.violations if "publish" in v and theirs.lower() in v]
                assert said, f"{user} may answer in the stream's place"
            finally:
                await other.close()
        assert got == [], got
    finally:
        await nc.close()


@pytest.mark.integration
async def test_live_a_broker_without_the_permission_holds_the_event(tmp_path, monkeypatch):
    """The worker may start before the broker reads its new permissions: nothing is sent, and it is
    not the event's fault."""
    _require_live()
    ours = f'subscribe: {{ allow: ["_INBOX_{OUTBOX}.>"] }}'
    text = CONF.read_text(encoding="utf-8")
    assert text.count(ours) == 1
    old = tmp_path / "old.conf"
    old.write_text(text.replace(ours, 'subscribe: { deny: [">"] }'), encoding="utf-8")
    monkeypatch.setattr(sys.modules[__name__], "CONF", old)
    b = _Broker(tmp_path)
    monkeypatch.setenv("SSL_CERT_DIR", f"{b.ca_dir}:/etc/ssl/certs")
    workers = _platform_import("api.phase_runtime_workers")
    try:
        await _until_ready(b)
        monkeypatch.setenv("NATS_URL", b.url(OUTBOX))
        with pytest.raises(workers.BrokerNotReachedError, match="nats_reply_inbox_refused"):
            await workers._publish_nats(OUTBOX_SUBJECT, {}, one_try=True, stored=True)
        await workers._publish_nats(OUTBOX_SUBJECT, {}, one_try=True)

        # The first PONG can come back before the refusal: with one question the worker missed
        # about 8 refusals in 100, and charged them to the event. Hence many first connections.
        async def opened() -> bool:
            nc, _ = await _connect(b, OUTBOX, inbox_prefix=workers.OUTBOX_INBOX_PREFIX)
            try:
                await workers._open_reply_inbox(nc)
                return True
            except workers.BrokerNotReachedError as exc:
                assert "nats_reply_inbox_refused" in str(exc)
                return False
            finally:
                await nc.close()

        missed = 0
        for _ in range(60):
            missed += sum(await asyncio.gather(*(opened() for _ in range(10))))
        assert missed == 0, f"{missed} of 600 refusals were not seen"
    finally:
        b.proc.terminate()
        await asyncio.to_thread(b.proc.wait, 5)
