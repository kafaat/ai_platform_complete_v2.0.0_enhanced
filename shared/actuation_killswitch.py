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

import re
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


def asks_only_to_close(request: Any) -> bool:
    """Whether an execution plan or an execution request asks for nothing but a close or a stop.

    Its commands say so when it names any, each of them, in the envelope and in its ``payload``;
    else its operation does. ``valve_close`` and ``Close valve`` name the same operation.
    """
    operation_type = request.operation_type
    command = getattr(request, "command_payload", None)  # a plan has none
    envelope = command if isinstance(command, Mapping) else {}
    inner = envelope.get("payload")
    layers = [envelope, inner if isinstance(inner, Mapping) else {}]
    commands = [layer[k] for layer in layers for k in ("command", "cmd") if layer.get(k)]
    if commands:
        return all(is_safe_direction(one) for one in commands)
    if not isinstance(operation_type, str) or len(operation_type) > 100:
        return False
    words = set(re.split(r"[\W_]+", operation_type.lower())) - {"valve", "irrigation", ""}
    return bool(words) and words <= {"close", "off", "stop"}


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
