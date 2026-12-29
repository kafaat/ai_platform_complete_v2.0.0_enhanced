"""shared/actuation_killswitch.py — استشارة مفتاح إيقاف طوارئ التشغيل (fail-closed).

سطر v29.5-op-1. مصدر البيانات: جدول ``actuation_killswitch`` (migrations/v133) —
صفّ لكلّ مفتاح إيقاف مُشتبَك بنطاق (tenant/field/valve). يُستشار على المسار الساخن
**قبل** أيّ تنفيذ فيزيائيّ (``send_mqtt_command`` في actuator-service، إدراج طابور
التوزيع في decision_dispatch).

قاعدة المطابقة (نيّة إيقاف صريحة — لا اختراع):
  • ``tenant`` — يوقف كلّ تشغيل هذا المستأجِر (يُطابق أيّ استشارة).
  • ``field``  — يوقف الحقل المُحدَّد فقط (يُطابق إن كان ``field_id`` المُستشار = مفتاح الحقل).
  • ``valve``  — يوقف الصمّام المُحدَّد فقط (يُطابق إن كان ``valve_id`` المُستشار = مفتاح الصمّام).
تُهمَل المفاتيح غير الفعّالة (``active=false``) والمنتهية (``expires_at <= now``).

**fail-closed**: تعذّر القاعدة (لا اتّصال/خطأ استعلام) ⇒ يُعتبَر التشغيل **مُوقَفاً**
(``halted=True``) — تماثُلاً مع idiom actuator-service (``_authorize_device_control``:
تعذّر التحقّق ⇒ رفض). لا نُشغّل الجهاز ونحن عاجزون عن التأكّد من عدم وجود إيقاف طوارئ.

الدالّة النقيّة ``match_killswitch`` قابلة للاختبار وحدةً (بلا قاعدة)؛ والغلاف اللاتزامنيّ
``is_actuation_halted`` يستعلم القاعدة (مع ضبط سياق المستأجِر لتفعيل RLS) ثمّ يُفوّضها.
"""

from __future__ import annotations

from collections.abc import Iterable, Mapping
from datetime import UTC, datetime
from typing import Any

# سبب افتراضيّ عند تعذّر القاعدة (fail-closed) — لا إيقاف صامت بلا نصّ مفهوم.
FAIL_CLOSED_REASON = "تعذّر التحقّق من مفتاح إيقاف الطوارئ — التشغيل مُوقَف بأمان (fail-closed)"

# الاتّجاه الآمن (safe direction): أوامرٌ تُعيد المُشغِّل إلى حالته الآمنة — إغلاق صمّام /
# إيقاف مضخّة — فتُطابق صيغة السلك ``CLOSE`` في ``_to_firmware_wire`` (actuator-service).
# مفتاح الإيقاف يمنع **إطلاق** الماء؛ وحجبُ الإغلاق تحته يترك الصمّام مفتوحاً حتّى سقف الأمان.
# The kill-switch exists to stop water; blocking CLOSE under it leaves a valve open until the
# firmware cap. Membership is exact (normalised), never a substring, so an unknown command is
# never treated as safe.
SAFE_DIRECTION_COMMANDS = frozenset({"close", "close_valve", "off", "stop", "stop_irrigation"})


def is_safe_direction(command: Any) -> bool:
    """دالّة نقيّة: هل الأمر في الاتّجاه الآمن (إغلاق/إيقاف)؟ المجهول ⇒ False (ليس آمناً)."""
    if not isinstance(command, str):
        return False
    return command.strip().lower() in SAFE_DIRECTION_COMMANDS


def command_layers(command: Any) -> list[dict[str, Any]]:
    """The command envelope and its nested ``payload``: the two places the adapter reads."""
    if not isinstance(command, dict):
        return []
    inner = command.get("payload")
    return [command, inner] if isinstance(inner, dict) else [command]


def opens_water(layers: Iterable[Mapping[str, Any]]) -> bool:
    """Unless every command named in the layers is a safe-direction close/stop, it may open.

    Reads both ``command`` and ``cmd`` on both layers: the actuator's parser accepts either
    key (``_parse_dispatch_command``), so a decoy ``payload.command = "close"`` beside an
    outer ``cmd = "open_valve"`` must not pass as a close.
    """
    commands = [
        layer[k] for layer in layers for k in ("command", "cmd") if layer.get(k) not in (None, "")
    ]
    return not commands or not all(is_safe_direction(c) for c in commands)


#: Where a command is named to a person. The actuator reads the first two, on two layers only.
TOLD_COMMAND_KEYS = ("command", "cmd", "action")
#: What a task to stop may hold beside its command: which valve, field and plan it is about.
_STOP_TASK_NAMES = frozenset(
    {"device_id", "device", "valve_id", "field_id", "zone_id", "decision_id"}
    | {"execution_plan_id", "dispatch_authorization_id"}
)


def told_commands(task: Any) -> list[Any]:
    """Every command a person's task names, however deep: a person reads all of it. One written as an
    object or a list is told as it stands, and is no word for a stop."""
    told, left = [], [("", task)]
    while left:
        key, value = left.pop()
        if str(key).strip().lower() in TOLD_COMMAND_KEYS:
            if value not in (None, ""):
                told.append(value)
        elif isinstance(value, Mapping):
            left.extend(value.items())
        elif isinstance(value, list):
            left.extend(("", item) for item in value)
    return told


def tells_to_open(target_type: Any, layers: list[Mapping[str, Any]]) -> bool:
    """Does the request name a command that may open water? For a device one that names nothing
    may; a person's task that names none tells of its plan only."""
    if target_type == "equipment":
        return opens_water(layers)
    return not all(is_safe_direction(c) for c in told_commands(layers[0] if layers else {}))


def _says_only_stop(task: Mapping[str, Any], *, stop_named: bool, places: set[str]) -> bool:
    for key, value in task.items():
        if value is None:
            continue
        if key == "payload" and isinstance(value, Mapping):
            clear = _says_only_stop(value, stop_named=stop_named, places=places)
        elif key in TOLD_COMMAND_KEYS:
            clear = is_safe_direction(value)
        elif key == "duration_sec":  # beside a named close it is the envelope of a device
            clear = stop_named and not isinstance(value, Mapping | list | str)
        elif key in ("zone_id", "field_id") and places:
            # Compare names only. A container holding another instruction is never a place.
            clear = _place(value) in places
        else:
            # A name is one word; "valve 3, open it first" is not.
            clear = key in _STOP_TASK_NAMES and len(str(value).split()) == 1
            clear = clear and not isinstance(value, Mapping | list)
        if not clear:
            return False
    return True


def _place(name: Any) -> str | None:
    """A place by its name or its number: 7 and "7" are one zone, as the plan's binding reads them."""
    if isinstance(name, str) or type(name) is int:
        return str(name).strip() or None
    return None


def _places(plan_zones: Any) -> set[str]:
    named = map(_place, plan_zones) if isinstance(plan_zones, list) else ()
    return {name for name in named if name}


def sends_a_person_to_stop(
    plan_operation: Any, plan_zones: Any, target_type: Any, layers: list[Mapping[str, Any]]
) -> bool:
    """A task under an approved plan to stop that says nothing else: "go and stop the irrigation".
    Like a device's CLOSE it waits for nothing: not for the ledger, nor for the state of advice.

    Nobody here can judge free text, a quantity or a field it does not know, so a task that holds
    one is read as any other task is. Without it the same stop goes out at once. Whether a name of
    one word names what it says is not looked at here.
    """
    task = layers[0] if layers else {}
    return (
        target_type == "task"
        and is_safe_direction(plan_operation)
        and _says_only_stop(task, stop_named=bool(told_commands(task)), places=_places(plan_zones))
    )


def tells_a_person_only_to_stop(
    target_type: Any, layers: list[Mapping[str, Any]], plan_zones: Any = None
) -> bool:
    """A task that names a stop and nothing else, whatever plan it stands under. A task that names
    no command tells of its plan, so it is not one. ``plan_zones``: the places its plan names, which
    the task has to repeat; without them only a name of one word passes."""
    task = layers[0] if layers else {}
    return (
        target_type == "task"
        and bool(told_commands(task))
        and _says_only_stop(task, stop_named=True, places=_places(plan_zones))
    )


def acts(target_type: Any, layers: Iterable[Mapping[str, Any]]) -> bool:
    """Everything but a device's CLOSE, which must never wait for the state of some advice.

    The one rule for who is asked about advice on the way to a valve: a request's name does not
    count, a request that names no command counts as acting, and only ``equipment``, as it is
    written, is a device. A person's task is read by a person, whatever command it names.
    """
    return target_type != "equipment" or opens_water(layers)


def closes_a_device(request: Any) -> bool:
    """Whether an execution request is a device's CLOSE and nothing else."""
    return not acts(request.target_type, command_layers(request.command_payload))


#: Every character ``str.strip`` removes (a test derives the same set). SQL ``btrim`` removes
#: only the characters it is given.
STRIPPED_CHARS = (
    "\t\n\x0b\x0c\r\x1c\x1d\x1e\x1f \x85\xa0\u1680\u2000\u2001\u2002\u2003\u2004\u2005\u2006\u2007"
    "\u2008\u2009\u200a\u2028\u2029\u202f\u205f\u3000"
)
_SQL_STRIPPED_CHARS = "E'" + "".join(f"\\u{ord(c):04X}" for c in STRIPPED_CHARS) + "'"


def sql_canonical_command(expression: str) -> str:
    """The SQL twin of ``is_safe_direction``'s normalisation (``strip().lower()``)."""
    return f"lower(btrim({expression}, {_SQL_STRIPPED_CHARS}))"


def sql_is_safe_direction(payload: str, commands: str) -> str:
    """SQL condition: does the jsonb command ``payload`` name a CLOSE/stop command?

    Reads ``command``, or ``cmd`` when it is absent or empty, as the actuator does. ``commands``
    is the placeholder bound to ``SAFE_DIRECTION_COMMANDS``. Never NULL, so it can order rows.
    """
    command = f"COALESCE(NULLIF({payload} ->> 'command', ''), {payload} ->> 'cmd')"
    return f"(({sql_canonical_command(command)} = ANY({commands}::text[])) IS TRUE)"


def match_killswitch(
    switches: Iterable[Mapping[str, Any]],
    *,
    field_id: str | None = None,
    valve_id: str | None = None,
    now: datetime | None = None,
) -> tuple[bool, str | None]:
    """منطق المطابقة النقيّ: هل يوقف أيّ مفتاح من ``switches`` هذه الاستشارة؟

    كلّ عنصر Mapping له المفاتيح: ``scope`` · ``field_id`` · ``valve_id`` · ``active``
    · ``reason`` · ``expires_at`` (aware أو None). يُعيد ``(halted, reason)`` — سبب أوّل
    مفتاح مُطابِق، أو ``(False, None)`` إن لم يُطابق شيء. لا يمسّ القاعدة (اختبار وحدة).
    """
    now = now or datetime.now(UTC)
    for sw in switches:
        if not sw.get("active", True):
            continue
        expires_at = sw.get("expires_at")
        if expires_at is not None and expires_at <= now:
            continue  # منتهٍ ⇒ لا يوقف
        scope = sw.get("scope")
        if scope == "tenant":
            return True, sw.get("reason")
        if (
            scope == "field"
            and field_id is not None
            and str(sw.get("field_id") or "").strip() == str(field_id).strip()
        ):
            return True, sw.get("reason")
        if scope == "valve" and valve_id is not None and sw.get("valve_id") == valve_id:
            return True, sw.get("reason")
    return False, None


async def is_actuation_halted(
    conn: Any,
    tenant_id: str,
    field_id: str | None = None,
    valve_id: str | None = None,
    *,
    command: str | None = None,
    since: datetime | None = None,
) -> tuple[bool, str | None]:
    """يستشير القاعدة: هل التشغيل مُوقَف لهذا (المستأجِر، الحقل، الصمّام)؟ (fail-closed).

    ``command`` اختياريّ: أمرٌ في الاتّجاه الآمن (``is_safe_direction``) لا يُحجَب — لا بمفتاحٍ
    مُشتبَك ولا بتعذّر القاعدة — فيُعاد ``(False, None)`` دون استعلام. غيابُه يحفظ السلوك السابق.

    يضبط ``app.current_tenant`` ضمن معاملة (SET LOCAL) لتفعيل RLS ثمّ يقرأ المفاتيح
    الفعّالة غير المنتهية ويُفوّض ``match_killswitch``. أيّ استثناء (لا اتّصال/خطأ) ⇒
    ``(True, FAIL_CLOSED_REASON)`` — لا تشغيل بلا تأكّد من غياب إيقاف الطوارئ.

    ``since``: a stop engaged at or after this moment counts even if it was released since, and one
    that was on then and has expired. For a command that a stop refuses for good, however late
    somebody looks. (When a stop is released by hand the row does not say when: one that was
    engaged before ``since`` and released after it cannot be told.)

    ``conn``: اتّصال asyncpg (قد يكون داخل معاملة مستأجِر قائمة — نفتح savepoint آمناً).
    """
    if is_safe_direction(command):
        return False, None
    try:
        async with conn.transaction():
            # SET LOCAL app.current_tenant — يُفعّل RLS (FORCE) كي تُرى صفوف المستأجِر.
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", str(tenant_id))
            rows = await conn.fetch(
                """SELECT scope, field_id, valve_id, active, reason, expires_at
                   FROM actuation_killswitch
                   WHERE active = TRUE
                     AND tenant_id = $1::uuid
                     AND (expires_at IS NULL OR expires_at > now())""",
                str(tenant_id),
            )
            if since is not None:
                past = await conn.fetch(
                    """SELECT scope, field_id, valve_id, reason FROM actuation_killswitch
                        WHERE tenant_id = $1::uuid
                          AND (engaged_at >= $2 OR (active = TRUE AND expires_at > $2))""",
                    str(tenant_id),
                    since,
                )
                rows = [*rows, *past]  # neither ``active`` nor ``expires_at``: they match
    except Exception:  # noqa: BLE001 — fail-closed: تعذّر التأكّد ⇒ يُعتبَر مُوقَفاً
        return True, FAIL_CLOSED_REASON
    return match_killswitch(rows, field_id=field_id, valve_id=valve_id)
