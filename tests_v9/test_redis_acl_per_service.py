"""مستخدمُ ACL لكلّ خدمة في Redis — ``REDIS-SHARED-PASSWORD-NO-ACL-01``.

**العطلُ مقيسٌ على main@ec3927ce:** خادما Redis في ``docker-compose.v9.yml`` (``sahool-redis`` الكاش
و``sahool-redis-state`` الحالةُ الأمنيّة) يُقلِعان بـ``--requirepass "${REDIS_PASSWORD}"`` وحدَه،
وثلاثةَ عشرَ عميلاً يحملون الكلمةَ نفسَها (``redis://:${REDIS_PASSWORD}@…``). فكلُّ عميلٍ هو
المستخدمُ ``default`` بـ``+@all ~* &*``: خدمةُ TTS تستطيع ``FLUSHALL`` على الكاش، وأيُّ عميلٍ على
redis-state يقرأ رموزَ التحديث ويمسح قفلَ الحسابات. لا ACL في أيّ ملفّ compose.

**قرارُ المالك (2026-09-30): مستخدمو ACL لكلّ خدمة.** المصدرُ الواحد
``docs/architecture/redis_acl_matrix.json``: لكلّ خدمةٍ أوامرُها ومفاتيحُها وقنواتُها مشتقّةً من
شيفرتها بـpath:line، وسطرُ أمر الخادم يُطابقه حرفيّاً. وما يحرسه هذا الملفّ طبقتان:

① **عقدٌ ساكن** (``unit``): ``default`` معطَّل · ``--user`` كلٌّ منها يُصيَّر من المصفوفة بلا زيادة
   ولا نقص · كلُّ خدمةٍ في v9 تتّصل بـRedis لها مستخدمٌ باسمها لا يشاركها فيه أحد · لا مستخدمَ
   خدمةٍ يملك أمراً من الصنف الإداريّ/الخطِر ولا ``~*``/``&*`` · كلُّ رابطِ عميلٍ يحمل اسمَه
   ومتغيّرَ كلمةِ سرّه هو · شواهدُ المصفوفة موجودةٌ في الشيفرة · و``&`` في سطر الأمر مُنصَّصة
   (compose يقطع السطرَ عند ``&`` العارية بصمت — مقيسٌ بـ``docker compose config``: 17 وسيطاً
   من 175، فيسقط كلُّ مستخدمٍ بعد المشغِّل).

② **إثباتٌ حيّ على redis-server حقيقيّ** (``integration``، يُتخطّى بلا الملفّ التنفيذيّ ويفشل بدله
   مع ``REDIS_ACL_LIVE_REQUIRED=1``): سطرُ الأمر من compose نفسُه بكلمات سرٍّ مختلفة لكلّ مستخدم.
   الكلمةُ المشتركة وحدَها تُرَدّ؛ كلُّ مستخدمٍ يتّصل برابطه عبر redis-py ويُنفِّذ ما له؛ و``FLUSHALL``
   و``CONFIG`` و``KEYS`` ومفتاحٌ خارج أنماطه وقناةٌ خارج قنواته كلُّها ``NOPERM``.
"""

from __future__ import annotations

import asyncio
import contextlib
import fnmatch
import functools
import hashlib
import json
import os
import re
import runpy
import shlex
import shutil
import socket
import subprocess
import time
import warnings
from pathlib import Path

import pytest
import yaml

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
COMPOSE = ROOT / "docker-compose.v9.yml"
MATRIX = ROOT / "docs" / "architecture" / "redis_acl_matrix.json"
ENV_EXAMPLE = ROOT / ".env.example"
SERVERS = ("sahool-redis", "sahool-redis-state")
_VAR = re.compile(r"\$\{([A-Z][A-Z0-9_]*)(?::([?-])([^}]*))?\}")
_REDIS_PW_VAR = re.compile(r"\$\{(REDIS_(?:[A-Z_]+_)?PASSWORD)(?:[:?-][^}]*)?\}")


@functools.cache
def _matrix() -> dict:
    return json.loads(MATRIX.read_text(encoding="utf-8"))


def _password_for(var: str) -> str:
    """كلمةُ سرٍّ ستّ‑عشريّة مختلفة لكلّ متغيّر — تُبنى ولا تُكتَب (gitleaks)."""
    return hashlib.sha256(f"redis-acl::{var}".encode()).hexdigest()[:32]


@functools.cache
def _compose_raw() -> dict:
    return yaml.safe_load(COMPOSE.read_text(encoding="utf-8"))


@functools.cache
def _compose() -> dict:
    """compose مُستوفى كما يستوفيه هو والمتغيّراتُ غيرُ مضبوطة: ``${REDIS_*PASSWORD}`` بكلمته،
    و``${VAR:-default}`` بافتراضه (رابطُ ai-agronomist متداخلٌ فيه)، والباقي بقيمةٍ محايدة."""
    text = _REDIS_PW_VAR.sub(
        lambda m: _password_for(m.group(1)), COMPOSE.read_text(encoding="utf-8")
    )
    return yaml.safe_load(_VAR.sub(lambda m: m.group(3) if m.group(2) == "-" else "x", text))


def _argv(server: str) -> list[str]:
    cmd = _compose()["services"][server]["command"]
    return [str(a) for a in cmd] if isinstance(cmd, list) else shlex.split(str(cmd))


def _user_rules(argv: list[str]) -> dict[str, list[str]]:
    """``--user <name> <rules…>`` ⇒ {الاسم: القواعد} بترتيبها."""
    users: dict[str, list[str]] = {}
    i = 0
    while i < len(argv):
        if argv[i] == "--user":
            name, j = argv[i + 1], i + 2
            rules: list[str] = []
            while j < len(argv) and not argv[j].startswith("--"):
                rules.append(argv[j])
                j += 1
            assert name not in users, f"المستخدم {name} مُعرَّف مرّتين"
            users[name] = rules
            i = j
            continue
        i += 1
    return users


def _expected_rules(server: str) -> dict[str, list[str]]:
    """القواعدُ كما تُصيَّر من المصفوفة — الصيغةُ الوحيدة المقبولة في compose."""
    s = _matrix()["servers"][server]
    out = {"default": list(_matrix()["default_user_rule"])}
    admin = s["admin"]
    out[admin["user"]] = ["on", ">" + _password_for(admin["password_env"]), "~*", "&*", "+@all"]
    for name, u in s["users"].items():
        out[name] = (
            ["on", ">" + _password_for(u["password_env"]), "resetkeys", "resetchannels", "-@all"]
            + [f"+{c}" for c in u["commands"]]
            + [f"~{k}" for k in u["keys"]]
            + [f"&{c}" for c in u["channels"]]
            + [_selector_rule(sel) for sel in u.get("selectors", [])]
        )
    return out


def _selector_keys(selector: dict) -> list[str]:
    return selector.get("keys", selector.get("read_keys", []))


def _selector_rule(sel: dict) -> str:
    """Render a Redis 7 selector as a single Compose command argument."""
    prefix = "%R~" if "read_keys" in sel else "~"
    tokens = [f"+{c}" for c in sel["commands"]] + [f"{prefix}{k}" for k in _selector_keys(sel)]
    return "(" + " ".join(tokens) + ")"


def _service_users() -> list[tuple[str, str, dict]]:
    return [
        (server, name, u)
        for server in SERVERS
        for name, u in _matrix()["servers"][server]["users"].items()
    ]


def _env(svc: dict) -> dict[str, str]:
    env = svc.get("environment") or {}
    if isinstance(env, list):
        env = dict(str(e).partition("=")[::2] for e in env)
    return {str(k): str(v) for k, v in env.items()}


# ── ① العقدُ الساكن ─────────────────────────────────────────────────────────────


@pytest.mark.parametrize("server", SERVERS)
def test_redis_server_disables_the_default_user_and_drops_the_shared_password(server):
    argv = _argv(server)
    users = _user_rules(argv)
    assert users.get("default") == _matrix()["default_user_rule"], (
        f"{server}: المستخدمُ default ليس `off resetpass resetkeys resetchannels -@all` "
        f"({users.get('default')!r}) ⇒ كلمةُ سرٍّ واحدة بلا اسم مستخدم تفتح Redis كلَّه."
    )
    assert "--requirepass" not in argv, (
        f"{server}: `--requirepass` يُعيد كلمةَ default المشتركة — ACL هو المصادقة وحدَه."
    )


@pytest.mark.parametrize("server", SERVERS)
def test_compose_acl_is_rendered_exactly_from_the_matrix(server):
    """لا مستخدمَ ولا قاعدةَ في compose بلا شاهدٍ في المصفوفة، ولا العكس."""
    actual = _user_rules(_argv(server))
    expected = _expected_rules(server)
    assert sorted(actual) == sorted(expected), (server, sorted(actual), sorted(expected))
    for name, rules in expected.items():
        assert actual[name] == rules, (
            f"{server}: قواعدُ {name} في compose {actual[name]} ≠ المصفوفة {rules}"
        )


@pytest.mark.parametrize("server", SERVERS)
def test_redis_command_has_no_unquoted_shell_metacharacter(server):
    """compose يُقسِّم ``command`` النصّيّ بمحلِّل صدفة، و``&`` العارية تُنهي السطر بصمت.

    مقيسٌ بـ``docker compose config``: ``~* &* +@all`` غيرُ مُنصَّصة ⇒ ``['…', '>pw', '~*']`` ثمّ لا
    شيء — 17 وسيطاً من 175، فكلُّ مستخدمٍ بعد المشغِّل لا يُعرَّف ويُرَدّ كلُّ عميل ``WRONGPASS``.
    """
    raw = _compose_raw()["services"][server]["command"]
    if isinstance(raw, list):
        return
    lexer = shlex.shlex(str(raw), posix=True, punctuation_chars=True)
    lexer.whitespace_split = True
    with_punct = list(lexer)
    assert with_punct == shlex.split(str(raw)), (
        f'{server}: محرفُ صدفةٍ عارٍ (& ; | < >) في command — نصِّصه (`"&chan"`) وإلّا قطع compose السطر.'
    )


def _owner(server: str, name: str) -> str:
    """خدمةُ compose التي يخصّها المستخدم: ``service`` إن صُرِّح به، وإلّا اسمُه.

    المنصّة لها مستخدمان (الكاش، و``sahool-platform-denylist`` على خادم الحالة —
    JWT-REVOCATION-WRITTEN-AND-READ-ON-DIFFERENT-REDIS-SERVERS-01)؛ ولا يُعار مستخدمٌ لخدمةٍ أخرى.
    """
    return _matrix()["servers"][server]["users"][name].get("service", name)


def test_every_redis_consuming_v9_service_has_its_own_user():
    """كلُّ خدمةٍ في v9 يحمل بيئتُها رابطاً إلى أحد خادمَي Redis لها مستخدمٌ باسمها (أو مُسنَدٌ إليها) عليه."""
    users = {(server, name) for server, name, _ in _service_users()}
    seen: dict[tuple[str, str], str] = {}
    for svc_name, svc in _compose_raw()["services"].items():
        if svc_name in SERVERS or not isinstance(svc, dict):
            continue
        for key, value in _env(svc).items():
            m = re.search(r"redis://([^:@/]*):[^@]*@(sahool-redis(?:-state)?):", value)
            if not m:
                continue
            username, server = m.groups()
            assert (server, username) in users, (
                f"{svc_name}.{key}: لا مستخدمَ {username} على {server}"
            )
            assert _owner(server, username) == svc_name, (
                f"{svc_name}.{key} يتّصل بـ{server} بالمستخدم {username!r} — "
                "لكلّ خدمةٍ مستخدمُها باسمها (لا كلمةَ سرٍّ مشتركة ولا مستخدمَ مُعار)."
            )
            assert username == svc_name or username.startswith(f"{svc_name}-"), (
                f"{username!r} مُسنَدٌ إلى {svc_name} واسمُه لا يبدأ باسمها — يُقرأ في CLIENT LIST كخدمةٍ أخرى"
            )
            seen[(server, username)] = key
    wired = {k for k in users if _matrix()["servers"][k[0]]["users"][k[1]]["client_env"]}
    assert set(seen) == wired, (sorted(set(seen) ^ wired), "مستخدمٌ بلا عميل أو عميلٌ بلا مستخدم")
    for server, name, u in _service_users():
        if u["client_env"]:
            assert seen[(server, name)] == u["client_env"], (name, seen[(server, name)])
    assert len(seen) >= 13, len(seen)


def test_no_two_services_share_a_user_or_a_password_variable():
    names = [name for _, name, _ in _service_users()]
    variables = [u["password_env"] for _, _, u in _service_users()]
    admins = {_matrix()["servers"][s]["admin"]["password_env"] for s in SERVERS}
    assert len(names) == len(set(names)), names
    assert len(variables) == len(set(variables)), variables
    assert not admins & set(variables), "كلمةُ المشغِّل لا تكون كلمةَ خدمة"


@pytest.mark.parametrize(
    "server,name,user", _service_users(), ids=[f"{s}::{n}" for s, n, _ in _service_users()]
)
def test_no_service_user_can_flush_reconfigure_or_reach_everything(server, name, user):
    forbidden = set(_matrix()["forbidden_for_service_users"])
    granted = set(user["commands"])
    assert not granted & forbidden, f"{name}: {sorted(granted & forbidden)}"
    assert not any(c.startswith("@") or "|" in c for c in granted), (
        f"{name}: صنفٌ أو أمرٌ فرعيّ ({sorted(granted)}) يتجاوز ما اشتُقّ من الشيفرة"
    )
    assert "*" not in user["keys"] and "*" not in user["channels"], f"{name}: ~* أو &*"
    selectors = user.get("selectors", [])
    for key in user["keys"] + [k for sel in selectors for k in _selector_keys(sel)]:
        assert re.fullmatch(r"[a-z][a-z0-9:_-]*(?::\*)?", key) and ":" in key, (
            f"{name}: نمطُ مفتاح بلا بادئةٍ مُسمّاة ({key!r})"
        )
    for sel in selectors:
        assert set(sel) in ({"commands", "read_keys"}, {"commands", "keys"}), (name, sel)
        commands = set(sel["commands"])
        assert commands and _selector_keys(sel), (name, sel)
        assert not commands & forbidden, (name, commands & forbidden)
        assert not any(c.startswith("@") or "|" in c for c in commands), (name, commands)


def test_each_client_url_uses_its_own_password_variable_and_never_the_admin_one():
    text = COMPOSE.read_text(encoding="utf-8")
    owners = {
        u["password_env"]: (server, name) for server, name, u in _service_users() if u["client_env"]
    }
    found = re.findall(
        r"redis://([a-z0-9-]*):\$\{([A-Z_]+)(?::\?[^}]*)?\}@(sahool-redis(?:-state)?):", text
    )
    assert len(found) >= 13, found
    for username, var, server in found:
        assert var != "REDIS_PASSWORD", f"{username}: كلمةُ المشغِّل في رابط عميل"
        assert owners.get(var) == (server, username), (
            f"رابطُ {username}@{server} يحمل ${{{var}}} وهي كلمةُ {owners.get(var)}"
        )
    for svc_name, svc in _compose_raw()["services"].items():
        if svc_name in SERVERS or not isinstance(svc, dict):
            continue
        for key, value in _env(svc).items():
            assert "${REDIS_PASSWORD" not in value, (
                f"{svc_name}.{key} يحمل REDIS_PASSWORD — صارت كلمةَ المشغِّل وحدَه"
            )


def test_decision_service_replay_url_stays_operator_supplied():
    """``DECISION_WORKER_ASSERTION_REDIS_URL`` يضبطه المشغِّل؛ مستخدمُه معرَّفٌ لينجح حين يُضبَط."""
    env = _env(_compose_raw()["services"]["sahool-decision-service"])
    assert env["DECISION_WORKER_ASSERTION_REDIS_URL"] == "${DECISION_WORKER_ASSERTION_REDIS_URL:-}"
    user = _matrix()["servers"]["sahool-redis"]["users"]["sahool-decision-service"]
    assert user["client_env"] is None and "sahool-decision-service" in user["client_env_note"]


def _evidence():
    for _server, name, u in _service_users():
        for ev in u["evidence"]:
            yield pytest.param(name, ev, id=f"{name}::{ev['path']}:{ev['line']}")


@pytest.mark.parametrize("name,ev", list(_evidence()))
def test_matrix_evidence_still_exists_in_the_code(name, ev):
    """الشاهدُ يبقى في الملفّ (السطرُ إعلاميٌّ عند ``measured_on``؛ النصُّ هو المُلزِم)."""
    lines = (ROOT / ev["path"]).read_text(encoding="utf-8").splitlines()
    assert any(ev["needle"] in line for line in lines), (
        f"{name}: الشاهد {ev['needle']!r} غاب من {ev['path']} — أعِد اشتقاق صلاحيّاته"
    )
    assert 1 <= ev["line"] <= len(lines), ev


#: الطريقةُ في الشاهد ``<receiver>.<method>(`` — يُستبعد قارئُ البيئة (``env.get``) لأنّه ليس عميلاً.
_CLIENT_CALL = re.compile(r"(?<![\w.])([A-Za-z_][\w.]*)\.([a-z_]+)\s*\(")
_NOT_A_CLIENT = {"env", "os.environ", "os", "json", "str", "dict"}
_LITERAL_WIRE_COMMAND = re.compile(
    r"""\s*(?P<quote>['"])(?P<command>[A-Za-z][A-Za-z0-9_-]*)(?P=quote)"""
)


def _wire_command(method: str) -> str | None:
    """الأمرُ الذي تُرسله redis-py فعلاً لطريقتها — من المكتبة المثبّتة لا من الاسم.

    مقيسٌ: ``incr()`` تُرسل ``INCRBY key 1`` لا ``INCR``، فمستخدمٌ مُنح ``+incr`` وحدَه يُرَدّ
    عليه ``NOPERM`` من كلّ عدّاد (إيصال المختبر main-98f7bc2c-redis-acl-v1). لا اتّصال هنا:
    تُعترَض ``execute_command`` قبل أيّ شبكة، فتُقرأ الكلمةُ الأولى ولا يُنفَّذ شيء."""
    import inspect

    import redis

    attr = getattr(redis.Redis, method, None)
    if not callable(attr) or method in {"pipeline", "pubsub", "close", "from_url"}:
        return None
    client = redis.Redis()
    sent: list[str] = []
    client.execute_command = lambda *a, **_k: sent.append(str(a[0]))  # type: ignore[method-assign]
    args = [
        "1"
        for p in inspect.signature(getattr(client, method)).parameters.values()
        if p.kind is p.VAR_POSITIONAL
        or (p.default is inspect.Parameter.empty and p.kind is p.POSITIONAL_OR_KEYWORD)
    ]
    with warnings.catch_warnings():
        warnings.simplefilter("ignore", DeprecationWarning)  # watch/unwatch خارج pipeline
        getattr(client, method)(*args)
    return sent[0].lower() if sent else None


def _evidenced_wire_command(
    method: str, arguments: str, *, advisor_connection: bool = False
) -> str | None:
    if advisor_connection:
        connection, separator, arguments = arguments.partition(",")
        if not separator or connection.strip() != "connection":
            raise ValueError("Advisor ACL evidence must name its pinned Redis connection")
    elif method != "execute_command":
        return _wire_command(method)
    # The client forwards the literal directly, so a synthesized argument would
    # replace the verb and make this check validate the wrong command.
    literal = _LITERAL_WIRE_COMMAND.match(arguments)
    if literal is None:
        raise ValueError(f"ACL evidence must name the literal Redis wire command: {arguments!r}")
    return literal.group("command").lower()


@pytest.mark.parametrize(
    "server,name,user",
    _service_users(),
    ids=[n for _, n, _u in _service_users()],
)
def test_every_evidenced_client_call_sends_a_command_the_user_is_granted(server, name, user):
    """ما يُمنح هو ما تُرسله المكتبة، لا اسمُ الطريقة: كلُّ ``client.<method>(`` في الشواهد يُترجَم
    بـredis-py نفسها إلى أمرٍ على السلك، ويجب أن يكون في أوامر المستخدم أو محدِّداته."""
    problems = _evidence_problems(server, name, user)
    assert not problems, "\n".join(problems)


def _evidence_problems(server: str, name: str, user: dict) -> list[str]:
    """كلُّ شاهدٍ يُترجَم أمرُه ويُقارَن بمنح المستخدم — ``[]`` إن لم يكن خلل."""
    granted = set(user["commands"]) | {
        c for sel in user.get("selectors", []) for c in sel["commands"]
    }
    problems = []
    for ev in user["evidence"]:
        calls = _evidenced_calls(ev["needle"], source_path=ev["path"])
        if ev.get("granted", True) is False and not calls:
            problems.append(
                f"{name}: {ev['path']} معلَّمٌ granted:false وإبرتُه لا تستدعي أمراً — "
                "العلامةُ لا تُعفي إلّا استدعاءً يُترجَم إلى أمر"
            )
        for receiver, method, wire in calls:
            if ev.get("granted", True) is False:
                problem = _granted_false_problem(ev, wire, granted)
                if problem is not None:
                    problems.append(f"{name}: {problem}")
                continue
            if wire not in granted:
                problems.append(
                    f"{server}/{name}: {ev['path']} يستدعي {receiver}.{method}() فتُرسل redis-py "
                    f"{wire.upper()} — والمستخدمُ لا يملكه ({sorted(granted)}). امنحه في "
                    "redis_acl_matrix.json وأعِد تصيير compose"
                )
    return problems


_WHY = "the middleware is built without a client, so this path never reaches Redis at all"


@pytest.mark.parametrize(
    "evidence,commands,expected",
    [
        ({"path": "a.py", "needle": "await r.get(k)"}, ["get"], 0),
        ({"path": "a.py", "needle": "await r.incr(k)"}, ["get"], 1),
        ({"path": "a.py", "needle": "await r.incr(k)"}, ["incrby"], 0),
        ({"path": "a.py", "needle": "await r.execute_command ('INCR', k)"}, ["incr"], 0),
        ({"path": "a.py", "needle": "await r.execute_command ('INCR', k)"}, ["incrby"], 1),
        ({"path": "a.py", "needle": "await r.decr(k)", "granted": False, "why": _WHY}, ["get"], 0),
        (
            {"path": "a.py", "needle": "await r.decr(k)", "granted": False, "why": _WHY},
            ["decrby"],
            1,
        ),
        ({"path": "a.py", "needle": "await r.decr(k)", "granted": False, "why": "x"}, ["get"], 1),
        ({"path": "a.py", "needle": "s = Store(x)", "granted": False, "why": _WHY}, ["get"], 1),
    ],
    ids=[
        "granted",
        "ungranted",
        "incr-needs-incrby",
        "explicit-incr",
        "explicit-incr-cannot-use-incrby",
        "granted-false-ok",
        "granted-false-but-granted",
        "granted-false-no-why",
        "granted-false-no-command",
    ],
)
def test_evidence_problems_judges_each_case(evidence, commands, expected):
    """الفاحصُ نفسُه مُختبَر: حذفُ أيّ فرعٍ منه (المنحُ، granted:false، الأمرُ المفقود) يُسقط حالة."""
    user = {"commands": commands, "evidence": [evidence]}
    assert len(_evidence_problems("srv", "svc", user)) == expected


#: عائلةُ العدّادات: طرقٌ تُرسل redis-py لها أمراً غيرَ اسمها (``incr`` ⇒ ``INCRBY``، ``decr`` ⇒ ``DECRBY``).
_COUNTER_COMMANDS = frozenset(
    {"incr", "incrby", "decr", "decrby", "incrbyfloat", "hincrby", "hincrbyfloat", "zincrby"}
)
_COUNTER_NAMES = "|".join(sorted(_COUNTER_COMMANDS))
#: استدعاء أو إحالة إلى الطريقة أو أمر حرفي على السلك.
_COUNTER_CALL = re.compile(
    rf"""\.\s*(?:{_COUNTER_NAMES})\b"""
    rf"""|\bgetattr\s*\(\s*[^,]+,\s*(?P<attribute>['"])(?:{_COUNTER_NAMES})(?P=attribute)"""
    rf"""|\.\s*execute_command\s*\(\s*(?P<literal>['"])(?i:{_COUNTER_NAMES})(?P=literal)"""
)
_CODE_ROOTS = ("services", "shared", "bots", "agents")


def _evidenced_calls(needle: str, *, source_path: str | None = None) -> list[tuple[str, str, str]]:
    """استدعاءات العميل وأوامرها الفعلية على السلك في سطر الشاهد."""
    calls = []
    for call in _CLIENT_CALL.finditer(needle):
        receiver, method = call.groups()
        if receiver in _NOT_A_CLIENT:
            continue
        advisor_connection = (
            receiver == "self"
            and method == "_command"
            and source_path == "services/ai_agronomist/agent_stores.py"
        )
        wire = _evidenced_wire_command(
            method, needle[call.end() :], advisor_connection=advisor_connection
        )
        if wire is not None:
            calls.append((receiver, method, wire))
    return calls


def _granted_false_problem(ev: dict, wire: str, granted: set[str]) -> str | None:
    """``granted: false`` يُعفي استدعاءً لا يبلغ Redis — بشرط ألّا يكون أمرُه ممنوحاً وأن يُكتب السبب."""
    if wire in granted:
        return f"{ev['path']} معلَّمٌ granted:false لكنّ {wire.upper()} ممنوح — احذف العلامة أو المنحة"
    if len(ev.get("why", "").strip()) <= 40:
        return f"{ev['path']} granted:false بلا سببٍ مكتوب في why"
    return None


def _uncovered(sites: list[tuple[str, int, str]], needles: list[tuple[str, str]]) -> list[str]:
    """مواضعُ لا يغطّيها شاهدٌ **على الملفّ نفسه** — إبرةٌ من ملفٍّ آخر لا تُحتسب."""
    return [
        f"{path}:{line_no}: {line.strip()}"
        for path, line_no, line in sites
        if not any(p == path and n in line for p, n in needles)
    ]


def _counter_call_sites() -> list[tuple[str, int, str]]:
    sites = []
    for root in _CODE_ROOTS:
        for f in sorted((ROOT / root).rglob("*.py")):
            rel = f.relative_to(ROOT)
            if "tests" in rel.parts or f.name.startswith("test_") or f.stem == "conftest":
                continue
            for i, line in enumerate(f.read_text(encoding="utf-8").splitlines(), 1):
                if _COUNTER_CALL.search(line) and not line.lstrip().startswith("#"):
                    sites.append((str(rel), i, line))
    return sites


def test_every_counter_call_site_is_an_evidence_needle():
    """لا يكفي أن تُترجَم الشواهدُ صحيحةً: موضعُ عدّادٍ جديد بلا شاهد لا يراه الاختبارُ أعلاه.

    فكلُّ سطرٍ يستدعي ``incr``/``decr`` وأخواتها في شيفرة الخدمات يجب أن يكون إبرةَ شاهدٍ
    لمستخدمٍ ما — ممنوحاً، أو معلَّماً ``granted: false`` بسببه."""
    needles = [(ev["path"], ev["needle"]) for _, _, u in _service_users() for ev in u["evidence"]]
    sites = _counter_call_sites()
    assert sites, "لا موضعَ عدّادٍ في الشيفرة — تغيّر النمط؟"
    missing = _uncovered(sites, needles)
    assert not missing, (
        "مواضعُ عدّادٍ بلا شاهدٍ في redis_acl_matrix.json — اشتقّ صلاحيّتَها (redis-py تُرسل "
        "INCRBY/DECRBY) أو علِّمها granted:false بسبب:\n" + "\n".join(missing)
    )


def test_the_scanned_roots_are_every_python_tree_that_talks_to_redis():
    """الجذورُ مُثبَّتةٌ صراحةً: لا يكفي شاهدٌ في المصفوفة لتثبيتها، فـ``shared/`` و``agents/`` بلا
    شاهد عدّادٍ اليوم، وحذفُهما لا يُسقط اختبارَ البلوغ. وكلُّ جذرٍ موجودٌ ويحوي بايثون."""
    assert set(_CODE_ROOTS) == {"services", "shared", "bots", "agents"}
    for root in _CODE_ROOTS:
        assert any((ROOT / root).rglob("*.py")), f"{root}/ لا يحوي بايثون — تغيّر التخطيط؟"


def test_the_scan_reaches_every_counter_needle_in_the_matrix():
    """الجذورُ الممسوحة مُثبَّتةٌ بالمصفوفة: كلُّ شاهدِ عدّادٍ يجب أن يجده المسح في ملفّه، فتضييقُ
    ``_CODE_ROOTS`` أو فلترٌ أوسع يُسقط هذا الاختبار بدل أن يُمرِّر موضعاً جديداً خارج المسح."""
    seen = {(path, line.strip()) for path, _, line in _counter_call_sites()}
    counter_needles = [
        (ev["path"], ev["needle"])
        for _, _, u in _service_users()
        for ev in u["evidence"]
        if _COUNTER_CALL.search(ev["needle"])
    ]
    assert counter_needles, "لا شاهدَ عدّادٍ في المصفوفة — تغيّر النمط؟"
    unseen = [
        f"{p}: {n}" for p, n in counter_needles if not any(sp == p and n in sl for sp, sl in seen)
    ]
    assert not unseen, "شواهدُ عدّادٍ لا يبلغها المسح:\n" + "\n".join(unseen)


@pytest.mark.parametrize(
    "line",
    [
        "    count = await _redis.incr(key)",
        "    count = await _redis.incr (key)",
        "    await self._r().decr(key)",
        "    bump = client.incrby",
        '    await getattr(_redis, "decr")(key)',
        "    r.zincrby(board, 1, member)",
        "    await r.hincrbyfloat(h, f, 0.5)",
        "    await r.execute_command ( 'InCr', key)",
        '    r.execute_command("HINCRBYFLOAT", h, f, 0.5)',
    ],
)
def test_counter_pattern_sees_each_call_form(line):
    """أشكالٌ فاتت النمطَ السابق (المسافة قبل القوس، getattr، الطريقة قيمةً، zincrby) يراها الآن."""
    assert _COUNTER_CALL.search(line), line


@pytest.mark.parametrize(
    "line",
    ["    self.incr_count += 1", "    stats.increment(key)", "    x = record.decrypted"],
)
def test_counter_pattern_ignores_lookalike_names(line):
    assert not _COUNTER_CALL.search(line), line


def test_uncovered_requires_the_needle_on_the_same_file():
    """إبرةٌ من ملفٍّ آخر لا تغطّي — وإلّا لغطّى شاهدُ auth كلَّ ``_redis.incr(key)`` في المستودع."""
    site = [("services/auth/otp.py", 9, "    count = await _redis.incr(key)")]
    assert _uncovered(site, [("services/auth/main.py", "count = await _redis.incr(key)")])
    assert not _uncovered(site, [("services/auth/otp.py", "count = await _redis.incr(key)")])


def test_granted_false_cannot_excuse_a_granted_or_unexplained_call():
    ev = {"path": "bots/x.py", "why": "w" * 60}
    assert _granted_false_problem(ev, "decrby", {"get", "decrby"})
    assert _granted_false_problem({**ev, "why": "short"}, "decrby", {"get"})
    assert _granted_false_problem({**ev, "why": " " * 60}, "decrby", {"get"})
    assert _granted_false_problem(ev, "decrby", {"get"}) is None
    assert _evidenced_calls("    await self._redis.decr(key)") == [
        ("self._redis", "decr", "decrby")
    ]
    assert _evidenced_calls("    await r.execute_command ('DECR', key)") == [
        ("r", "execute_command", "decr")
    ]
    assert _evidenced_calls("    pipe = self._redis.pipeline()") == []


def test_wire_command_reads_the_library_not_the_method_name():
    """شاهدٌ على أنّ الترجمة تُقاس: لو رجعت الدالةُ اسمَ الطريقة لما كشف الاختبارُ أعلاه شيئاً."""
    assert _wire_command("incr") == "incrby"
    assert _wire_command("delete") == "del"
    assert _wire_command("get") == "get"
    assert _evidenced_wire_command("incr", "key") == "incrby"
    assert _evidenced_wire_command("execute_command", '"INCR", key') == "incr"
    assert _evidenced_wire_command("execute_command", "'WAITAOF', 1, 0, timeout") == "waitaof"
    with pytest.raises(ValueError, match="literal Redis wire command"):
        _evidenced_wire_command("execute_command", "command, key")
    for verb in ("WATCH", "EXEC", "WAITAOF"):
        assert (
            _evidenced_wire_command("_command", f'connection, "{verb}"', advisor_connection=True)
            == verb.lower()
        )
    pinned_call = 'self._command(connection, "WAITAOF", 1, 0, timeout)'
    assert _evidenced_calls(pinned_call, source_path="services/ai_agronomist/agent_stores.py") == [
        ("self", "_command", "waitaof")
    ]
    assert _evidenced_calls(pinned_call, source_path="services/another_service/main.py") == []
    with pytest.raises(ValueError, match="literal Redis wire command"):
        _evidenced_wire_command("_command", "connection, *command", advisor_connection=True)
    with pytest.raises(ValueError, match="pinned Redis connection"):
        _evidenced_wire_command("_command", 'other, "EXEC"', advisor_connection=True)


_REDIS_CLIENT = re.compile(r"^\s*(?:import redis|from redis\b)|\bfrom_url\(|aioredis", re.M)


@pytest.mark.parametrize(
    "name,user",
    [(n, u) for _, n, u in _service_users() if u["basis"] == "connection-only"],
    ids=[n for _, n, u in _service_users() if u["basis"] == "connection-only"],
)
def test_connection_only_users_belong_to_services_without_a_redis_client(name, user):
    """مستخدمٌ بلا مفاتيح ولا قنوات صادقٌ ما دامت الخدمةُ لا تبني عميلاً — فإن بنته، اشتُقّ له."""
    assert not user["keys"] and not user["channels"], name
    assert set(user["commands"]) <= {"ping", "select"}, name
    for rel in user["code_paths"]:
        path = ROOT / rel
        files = [path] if path.is_file() else sorted(path.rglob("*.py"))
        assert files, rel
        for f in files:
            if "tests" in f.parts or f.name.startswith("test_"):
                continue
            hit = _REDIS_CLIENT.search(f.read_text(encoding="utf-8"))
            assert not hit, (
                f"{name}: {f.relative_to(ROOT)} يبني عميلَ Redis ({hit.group(0)!r}) — "
                "اشتقّ أوامرَه ومفاتيحَه في redis_acl_matrix.json بدل connection-only"
            )


def test_env_example_declares_every_redis_password_empty():
    declared = {}
    for line in ENV_EXAMPLE.read_text(encoding="utf-8").splitlines():
        m = re.match(r"^(REDIS_[A-Z_]*PASSWORD)=(.*)$", line)
        if m:
            declared[m.group(1)] = m.group(2)
    wanted = {u["password_env"] for _, _, u in _service_users()} | {"REDIS_PASSWORD"}
    assert wanted <= set(declared), sorted(wanted - set(declared))
    assert all(declared[v] == "" for v in wanted), {v: declared[v] for v in wanted if declared[v]}


# ── ② الإثباتُ الحيّ ────────────────────────────────────────────────────────────


def _redis_server_bin() -> str | None:
    return os.environ.get("REDIS_SERVER_BIN") or shutil.which("redis-server")


def _live_required() -> bool:
    return os.environ.get("REDIS_ACL_LIVE_REQUIRED") == "1"


def _free_port() -> int:
    with socket.socket() as s:
        s.bind(("127.0.0.1", 0))
        return s.getsockname()[1]


def _live_binary() -> str:
    pytest.importorskip("redis")
    binary = _redis_server_bin()
    if not binary:
        if _live_required():
            pytest.fail("REDIS_ACL_LIVE_REQUIRED=1 ولا redis-server (REDIS_SERVER_BIN أو PATH)")
        pytest.skip("لا redis-server — الإثباتُ الحيّ غير مقيس في هذه البيئة")
    return binary


@pytest.fixture(scope="module", params=SERVERS)
def live_server(request, tmp_path_factory):
    binary = _live_binary()
    server = request.param
    with _running_server(binary, server, tmp_path_factory.mktemp(server)) as (port, admin_client):
        yield server, port, admin_client


@contextlib.contextmanager
def _running_server(binary: str, server: str, workdir: Path):
    """redis-server بسطر أمر compose نفسه (``_argv``) على منفذٍ محلّيّ ⇒ (المنفذ، عميلُ المشغِّل)."""
    import redis

    port = _free_port()
    argv = [binary, *_argv(server)[1:]]
    argv += ["--port", str(port), "--bind", "127.0.0.1", "--dir", str(workdir), "--save", ""]
    log = workdir / "redis.log"
    argv += ["--logfile", str(log)]
    proc = subprocess.Popen(argv, stdout=subprocess.DEVNULL, stderr=subprocess.DEVNULL)  # noqa: S603
    admin = _matrix()["servers"][server]["admin"]
    admin_client = _login(port, admin["user"], _password_for(admin["password_env"]))
    try:
        deadline = time.monotonic() + 10
        while True:
            try:
                admin_client.ping()
                break
            except redis.exceptions.AuthenticationError as exc:
                pytest.fail(f"{server}: المشغِّل {admin['user']} لا يدخل بسطر compose ({exc})")
            except redis.exceptions.ConnectionError:
                if proc.poll() is not None or time.monotonic() > deadline:
                    out = log.read_text(encoding="utf-8", errors="replace") if log.exists() else ""
                    pytest.fail(f"{server}: redis-server لم يُقلِع بسطر compose:\n{out[-2000:]}")
                time.sleep(0.05)
        yield port, admin_client
    finally:
        admin_client.close()
        proc.terminate()
        with contextlib.suppress(subprocess.TimeoutExpired):
            proc.wait(timeout=10)
        if proc.poll() is None:
            proc.kill()
            proc.wait(timeout=10)


def _login(port: int, user: str | None, password: str):
    """اتّصالٌ بهويّةٍ بلا إعادة محاولة: الرفضُ يُرَدّ فوراً لا بعد تراجعٍ أُسّيّ."""
    import redis
    from redis.backoff import NoBackoff
    from redis.retry import Retry

    return redis.Redis(
        host="127.0.0.1",
        port=port,
        username=user,
        password=password,
        decode_responses=True,
        retry=Retry(NoBackoff(), 0),
    )


@pytest.mark.integration
def test_advisor_state_restores_approvals_and_audit_after_aof_restart(tmp_path):
    from services.ai_agronomist.agent_stores import RedisApprovalStore, RedisAuditStore

    binary = _live_binary()
    server = "sahool-redis-state"
    advisor_user = "sahool-ai-agronomist"
    advisor_password = _password_for("REDIS_AI_AGRONOMIST_PASSWORD")
    pending_status = "pending_human_approval"
    tenant = "aof-recovery-tenant"
    expected = {}
    audit = {
        "action": "approval_decided",
        "approval_id": "recovery-approved",
        "decision": "approved",
        "tenant_id": tenant,
    }

    with _running_server(binary, server, tmp_path) as (port, admin):
        with _login(port, advisor_user, advisor_password) as advisor:
            approvals = RedisApprovalStore(advisor)
            for status in ("pending", "approved", "denied"):
                approval_id = f"recovery-{status}"
                request = {
                    "id": approval_id,
                    "tenant_id": tenant,
                    "status": pending_status,
                    "input_hash": f"fixture-{status}",
                }
                approvals.create(request)
                if status != "pending":
                    request = {**request, "status": status}
                    assert approvals.transition(approval_id, tenant, pending_status, request)
                expected[approval_id] = request
            RedisAuditStore(advisor).append(audit)
        expirations = {
            approval_id: admin.pexpiretime(f"sahool:agent:approval:{approval_id}")
            for approval_id in expected
        }
        assert all(expiry > 0 for expiry in expirations.values())

    with _running_server(binary, server, tmp_path) as (port, admin):
        with _login(port, advisor_user, advisor_password) as advisor:
            approvals = RedisApprovalStore(advisor)
            assert {approval_id: approvals.get(approval_id) for approval_id in expected} == expected
            assert approvals.list_pending() == [expected["recovery-pending"]]
            (restored,) = RedisAuditStore(advisor).recent(tenant_id=tenant)
            assert restored.pop("audit_id") and restored.pop("recorded_at") > 0
            assert restored == audit
        assert {
            approval_id: admin.pexpiretime(f"sahool:agent:approval:{approval_id}")
            for approval_id in expected
        } == expirations


def _sample(pattern: str) -> str:
    return pattern.replace("*", "acl-probe")


def _dryrun(admin, user: str, *cmd: str) -> str:
    return str(admin.execute_command("ACL", "DRYRUN", user, *cmd))


#: كيف يُستدعى كلُّ أمرٍ ممنوح على مفتاحٍ/قناة — لـ``ACL DRYRUN`` (لا يُنفَّذ شيء).
_KEYED = {
    "type": ["{k}"],
    "get": ["{k}"],
    "set": ["{k}", "v"],
    "setex": ["{k}", "10", "v"],
    "del": ["{k}"],
    "exists": ["{k}"],
    "expire": ["{k}", "10"],
    "ttl": ["{k}"],
    "incr": ["{k}"],
    "incrby": ["{k}", "1"],
    "getdel": ["{k}"],
    "sadd": ["{k}", "m"],
    "srem": ["{k}", "m"],
    "smembers": ["{k}"],
    "rpush": ["{k}", "v"],
    "lrange": ["{k}", "0", "-1"],
    "ltrim": ["{k}", "0", "-1"],
    "watch": ["{k}"],
    "eval": ["return 1", "1", "{k}"],
}
_UNKEYED = {
    "ping": [],
    "select": ["0"],
    "scan": ["0"],
    # transaction control (sahool-ai-agronomist decisions): no key argument
    "multi": [],
    "exec": [],
    "unwatch": [],
    "waitaof": ["1", "0", "100"],
}
_CHANNEL = {"subscribe": ["{c}"], "unsubscribe": ["{c}"], "publish": ["{c}", "acl-probe"]}


@pytest.mark.integration
def test_live_the_shared_password_alone_is_refused(live_server):
    import redis

    server, port, _ = live_server
    admin_pw = _password_for(_matrix()["servers"][server]["admin"]["password_env"])
    for user, password in (("default", admin_pw), ("default", ""), (None, admin_pw)):
        with pytest.raises(redis.exceptions.AuthenticationError):
            _login(port, user, password).ping()


@pytest.mark.integration
def test_live_every_client_url_connects_as_its_user(live_server):
    """رابطُ العميل كما يكتبه compose (بمحلِّل redis-py) يتّصل ويُنفِّذ ``PING`` و``SELECT`` قاعدتِه."""
    import redis

    server, port, _ = live_server
    for svc_name, svc in _compose()["services"].items():
        for key, value in _env(svc).items() if isinstance(svc, dict) else ():
            m = re.search(rf"(redis://[^\s]*@){re.escape(server)}:6379(/\d+)?", value)
            if not m or svc_name in SERVERS:
                continue
            url = f"{m.group(1)}127.0.0.1:{port}{m.group(2) or ''}"
            client = redis.Redis.from_url(url, decode_responses=True)
            try:
                assert client.ping() is True, (svc_name, key)
            finally:
                client.close()


@pytest.mark.integration
def test_live_each_user_runs_its_commands_inside_its_patterns_only(live_server):
    server, port, admin = live_server
    every_pattern = {
        key
        for s in SERVERS
        for user in _matrix()["servers"][s]["users"].values()
        for grant in (user, *user.get("selectors", []))
        for key in _selector_keys(grant)
    } | {"sahool:acl-outsider:*", "unrelated"}
    for name, user in _matrix()["servers"][server]["users"].items():
        for cmd in user["commands"]:
            if cmd in _UNKEYED:
                assert _dryrun(admin, name, cmd, *_UNKEYED[cmd]) == "OK", (name, cmd)
                continue
            if cmd in _CHANNEL:
                for ch in user["channels"]:
                    args = [a.format(c=ch) for a in _CHANNEL[cmd]]
                    assert _dryrun(admin, name, cmd, *args) == "OK", (name, cmd, ch)
                continue
            own_patterns = set(user["keys"])
            for selector in user.get("selectors", []):
                if cmd in selector["commands"]:
                    own_patterns.update(_selector_keys(selector))
            for pattern in own_patterns:
                args = [a.format(k=_sample(pattern)) for a in _KEYED[cmd]]
                assert _dryrun(admin, name, cmd, *args) == "OK", (name, cmd, pattern)
            for other in every_pattern:
                key = _sample(other)
                if any(fnmatch.fnmatchcase(key, own) for own in own_patterns):
                    continue
                args = [a.format(k=key) for a in _KEYED[cmd]]
                verdict = _dryrun(admin, name, cmd, *args)
                assert verdict != "OK", f"{name}: {cmd} على {key!r} خارج أنماطه مسموح"


@pytest.mark.integration
def test_live_counters_increment_through_redis_py_as_their_user(live_server):
    """Use each evidenced counter call as its service's Redis user."""
    server, port, _admin = live_server
    counters = 0
    for name, user in _matrix()["servers"][server]["users"].items():
        calls = set()
        for evidence in user["evidence"]:
            if evidence.get("granted", True) is False:
                continue
            for _, method, wire in _evidenced_calls(
                evidence["needle"], source_path=evidence["path"]
            ):
                if wire in _COUNTER_COMMANDS:
                    calls.add((method, wire))

        # Keep #1830's measured redis-py compatibility for these two users. Their
        # current source calls INCR explicitly, while redis-py's incr() sends INCRBY.
        if name in {"sahool-platform", "sahool-auth"}:
            calls.add(("incr", "incrby"))
        if not calls:
            continue
        with _login(port, name, _password_for(user["password_env"])) as client:
            for method, wire in sorted(calls):
                for pattern in user["keys"]:
                    key = _sample(pattern)
                    args = [key]
                    if wire.startswith("h"):
                        args.extend(("counter", 1))
                    elif wire == "zincrby":
                        args.extend((1, "counter"))
                    elif wire not in {"incr", "decr"}:
                        args.append(1)
                    if method == "execute_command":
                        result = client.execute_command(wire.upper(), *args)
                    else:
                        result = getattr(client, method)(*args)
                    assert result is not None, (name, method, wire, key)
                    counters += 1
    assert counters, f"{server}: لا شاهدَ عدّادٍ ممنوحٍ على هذا الخادم — تغيّرت المصفوفة؟"


@pytest.mark.integration
def test_live_selectors_read_their_keys_and_write_nothing(live_server):
    """المحدِّد (``%R~``) يقرأ مفاتيحَه ولا يكتبها: أوامرُه للقراءة بشهادة الخادم (``COMMAND INFO``)،
    وتمرّ على مفاتيحه، وكلُّ أمرِ كتابةٍ يملكه المستخدمُ يُرفَض عليها، ولا يتّسع المحدِّدُ لمفاتيحه الأخرى."""
    server, _, admin = live_server
    every_pattern = {
        key
        for s in SERVERS
        for user in _matrix()["servers"][s]["users"].values()
        for grant in (user, *user.get("selectors", []))
        for key in _selector_keys(grant)
    }
    seen = 0
    for name, user in _matrix()["servers"][server]["users"].items():
        for sel in user.get("selectors", []):
            if "read_keys" not in sel:
                continue
            for cmd in sel["commands"]:
                info = admin.execute_command("COMMAND", "INFO", cmd)
                raw = info[cmd]["flags"] if isinstance(info, dict) else info[0][2]
                flags = {f.decode() if isinstance(f, bytes) else f for f in raw}
                assert "readonly" in flags and "write" not in flags, (name, cmd, sorted(flags))
                for pattern in sel["read_keys"]:
                    args = [a.format(k=_sample(pattern)) for a in _KEYED[cmd]]
                    assert _dryrun(admin, name, cmd, *args) == "OK", (name, cmd, pattern)
                for other in every_pattern - set(sel["read_keys"]):
                    args = [a.format(k=_sample(other)) for a in _KEYED[cmd]]
                    assert _dryrun(admin, name, cmd, *args) != "OK", (name, cmd, other)
            for pattern in sel["read_keys"]:
                for cmd in set(user["commands"]) - set(_UNKEYED) - set(sel["commands"]):
                    args = [a.format(k=_sample(pattern)) for a in _KEYED[cmd]]
                    assert _dryrun(admin, name, cmd, *args) != "OK", (name, cmd, pattern)
            seen += 1
    if server == "sahool-redis-state":
        assert seen, "لا محدِّدَ على خادم الحالة — أرضيّةُ auth لم تعد تُقرأ"


@pytest.mark.integration
@pytest.mark.parametrize("live_server", ["sahool-redis"], indirect=True)
def test_live_platform_scheduler_claim_and_release_use_only_the_period_keys(
    live_server, monkeypatch
):
    _, port, admin = live_server
    name = "sahool-platform"
    url = _env(_compose()["services"][name])["REDIS_URL"]
    monkeypatch.setenv("REDIS_URL", url.replace("sahool-redis:6379", f"127.0.0.1:{port}"))
    scheduler = runpy.run_path(str(ROOT / "services/sahool-platform/api/scheduler.py"))
    task = "acl-regression"
    claim_period = scheduler["_claim_period"]
    settle_period = scheduler["_settle_period"]
    key = scheduler["_PERIOD_KEY_PREFIX"] + task

    async def verify_period():
        claim = await claim_period(task, 30)
        assert isinstance(claim, str)
        assert await claim_period(task, 30) is False
        await settle_period(task, 30, "old-owner", ok=False)
        assert admin.get(key) == claim
        await settle_period(task, 30, claim, ok=False)
        assert admin.get(key) is None
        retry = await claim_period(task, 30)
        assert isinstance(retry, str)
        await settle_period(task, 30, retry, ok=True)
        assert admin.get(key) == retry
        assert admin.pttl(key) > 0

        client = scheduler["_period_redis"]()
        assert client.set(key, retry, px=1_000)
        original_pipeline = client.pipeline

        def pipeline_with_owner_change():
            pipe = original_pipeline()
            execute = pipe.execute

            def execute_after_owner_change():
                deadline = time.monotonic() + 2
                while admin.exists(key) and time.monotonic() < deadline:
                    time.sleep(0.01)
                assert client.set(key, "new-owner", nx=True, px=30_000)
                return execute()

            pipe.execute = execute_after_owner_change
            return pipe

        with monkeypatch.context() as race:
            race.setattr(client, "pipeline", pipeline_with_owner_change)
            await settle_period(task, 30, retry, ok=False)
        assert admin.get(key) == "new-owner"

    try:
        asyncio.run(verify_period())
    finally:
        scheduler["_period_redis"]().close()

    for other in ("sahool:weather:tile:acl-probe", "sahool:agent:approval:acl-probe"):
        assert _dryrun(admin, name, "SET", other, "value") != "OK"
        assert _dryrun(admin, name, "DEL", other) != "OK"
        assert _dryrun(admin, name, "WATCH", other) != "OK"
    assert _dryrun(admin, name, "EVAL", "return 1", "1", key) != "OK"


@pytest.mark.integration
def test_live_no_service_user_holds_an_admin_or_dangerous_command(live_server):
    """الأصنافُ من الخادم نفسه (``ACL CAT``) لا من قائمةٍ نكتبها."""
    server, _, admin = live_server
    risky = set(admin.execute_command("ACL", "CAT", "dangerous")) | set(
        admin.execute_command("ACL", "CAT", "admin")
    )
    assert {"flushall", "flushdb", "keys", "shutdown"} <= risky, sorted(risky)
    for name, user in _matrix()["servers"][server]["users"].items():
        assert not set(user["commands"]) & risky, (name, sorted(set(user["commands"]) & risky))
        for cmd in ("flushall", "flushdb", "keys", "monitor", "debug", "shutdown", "save"):
            args = {"keys": ["*"], "debug": ["sleep", "0"]}.get(cmd, [])
            assert _dryrun(admin, name, cmd, *args) != "OK", (name, cmd)


@pytest.mark.integration
def test_live_denials_are_real_noperm_for_command_key_and_channel(live_server):
    """تنفيذٌ فعليّ بهويّة كلّ مستخدم (لا DRYRUN): الأمرُ والمفتاحُ والقناةُ خارجَ ما له ⇒ NOPERM."""
    import redis

    server, port, admin = live_server
    admin.set("sahool:acl-outsider:canary", "1")
    for name, user in _matrix()["servers"][server]["users"].items():
        client = _login(port, name, _password_for(user["password_env"]))
        try:
            for cmd in (("FLUSHALL",), ("CONFIG", "GET", "*"), ("KEYS", "*")):
                with pytest.raises(redis.exceptions.NoPermissionError):
                    client.execute_command(*cmd)
            reader = next((c for c in ("get", "set", "smembers") if c in user["commands"]), None)
            if reader:
                args = [a.format(k="sahool:acl-outsider:canary") for a in _KEYED[reader]]
                with pytest.raises(redis.exceptions.NoPermissionError, match="key"):
                    client.execute_command(reader.upper(), *args)
            with pytest.raises(redis.exceptions.NoPermissionError):
                client.execute_command("SUBSCRIBE", "sahool:acl-outsider")
            with pytest.raises(redis.exceptions.NoPermissionError):
                client.publish(
                    "sahool:acl-outsider"
                    if "publish" in user["commands"]
                    else "raster:layer_evict",
                    "x",
                )
        finally:
            client.close()
    assert admin.get("sahool:acl-outsider:canary") == "1", "مُسِح المفتاحُ الحارس — FLUSHALL مرّ"


@pytest.mark.integration
def test_live_scripts_are_held_to_the_callers_acl(live_server):
    """Authorized raster/auth scripts work inside their ACL; other commands/keys remain denied."""
    import redis

    server, port, admin = live_server
    users = _matrix()["servers"][server]["users"]
    if server == "sahool-redis-state":
        assert users
        for name, user in users.items():
            with _login(port, name, _password_for(user["password_env"])) as client:
                assert client.ping()
                if name != "sahool-auth":
                    with pytest.raises(redis.exceptions.NoPermissionError):
                        client.eval("return 1", 0)
                    continue
                source = runpy.run_path(str(ROOT / "services/auth/session_tokens.py"))
                script = source["_STORE_REFRESH_LUA"]
                index = "sahool:user:refreshset:7"
                assert (
                    client.eval(
                        script,
                        3,
                        "sahool:refresh:old",
                        "sahool:refresh:old",
                        index,
                        "7:tenant-a",
                        60,
                        "old",
                        "",
                    )
                    == 1
                )
                assert (
                    client.eval(
                        script,
                        3,
                        "sahool:refresh:old",
                        "sahool:refresh:new",
                        index,
                        "7:tenant-a",
                        60,
                        "new",
                        "old",
                    )
                    == 1
                )
                assert client.smembers(index) == {"new"}
                assert client.eval(source["_REVOKE_USER_REFRESH_LUA"], 1, index) == 1
                assert client.get("sahool:refresh:new") is None
                for script_body, keys in [
                    ("return redis.call('flushall')", []),
                    ("return redis.call('get', KEYS[1])", ["outside-auth:fixture"]),
                ]:
                    with pytest.raises(
                        redis.exceptions.ResponseError,
                        match="(?i)can.t run|can.t access|permission|NOPERM",
                    ):
                        client.eval(script_body, len(keys), *keys)
        return
    u = users["sahool-raster-service"]
    client = _login(port, "sahool-raster-service", _password_for(u["password_env"]))
    release = (
        "if redis.call('get', KEYS[1]) == ARGV[1] then return redis.call('del', KEYS[1]) "
        "else return 0 end"
    )
    try:
        key = "sahool:raster:indicator-batch:acl-probe"
        assert client.set(key, "job-1", nx=True, ex=30)
        assert client.eval(release, 1, key, "job-1") == 1
        with pytest.raises(
            redis.exceptions.ResponseError, match="(?i)can.t run|can.t access|permission|NOPERM"
        ):
            client.eval("return redis.call('flushall')", 0)
        with pytest.raises(
            redis.exceptions.ResponseError, match="(?i)can.t run|can.t access|permission|NOPERM"
        ):
            client.eval("return redis.call('get', KEYS[1])", 1, "sahool:refresh:acl-probe")
    finally:
        client.close()
