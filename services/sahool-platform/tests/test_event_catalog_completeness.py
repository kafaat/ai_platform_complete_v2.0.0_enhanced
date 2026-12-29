"""حارس اكتمال سجلّ الأحداث (C-15/C-07): كلّ عضو EventType مسجَّل أو محجوز بسبب صريح.

كان `api/event_catalog.py` يعترف بأنّه لا حارس يربطه بـ`EventType` (api/event_bus.py)، فانحرف:
59 عضواً مقابل 40 مدخلاً. هذا الاختبار النقيّ (بلا قاعدة ولا شبكة) يفرض:

  1. كلّ عضو في `EventType` إمّا في `_CATALOG` وإمّا في `_RESERVED_NO_PRODUCER` أدناه.
  2. كلّ نوع في `_RESERVED_NO_PRODUCER` لا مُصدِر له فعلاً في شجرة المنصّة (فحص AST)،
     فلا تصير القائمة مخبأً لأنواع تُصدَر بلا توثيق.
  2ب. وبالعكس: كلّ نوع في `_CATALOG` له مُصدِر فعليّ، فلا يُعلَن حدث حيّ لا يُنشَر.
  3. لا مدخل في السجلّ أو القائمة لاسمٍ ليس عضواً في `EventType` (لا أسماء ميّتة).

«المُصدِر» = أيّ موضع خارج الاختبارات وخارج تعريف التعداد نفسه يكتب الحدث: نداء
`_emit_domain_event(conn, user, "NAME", ...)`، أو مرجع `EventType.NAME`/`EventType["NAME"]`،
أو وسيط `event_type="NAME"`/`event_type="<القيمة المنقّطة>"` في أيّ نداء.

وخدمة مالكة تكتب الحدث في outbox يُرحّله راوتر المنصّة (`_RELAYED_OUTBOXES`) مُصدِرٌ أيضاً،
بشرطين مقروءين من الشيفرة: دالّة في الخدمة تُدرج `event_type` في الجدول ويناديها أحد باسم
حرفيّ، ومُرحِّل في المنصّة يقرأ ذلك الاسم من الصفّ (`emit(event_type=EventType[<متغيّر>])`).
الأسماء تُستخرَج من نداءات الخدمة، فلا اسم حدث مكتوب هنا.
"""

from __future__ import annotations

import ast
import re
from functools import lru_cache
from pathlib import Path

import pytest
from api.event_bus import EventType
from api.event_catalog import _CATALOG

pytestmark = pytest.mark.unit

_PLATFORM_ROOT = Path(__file__).resolve().parent.parent
_EVENT_BUS = _PLATFORM_ROOT / "api" / "event_bus.py"
_SERVICES_ROOT = _PLATFORM_ROOT.parent

# جدول outbox → (الخدمة المالكة التي تكتبه، ملفّ المنصّة الذي يُرحّل صفوفه إلى `events`).
_RELAYED_OUTBOXES: dict[str, tuple[str, str]] = {
    "field_task_event_outbox": ("field-management-service", "api/routers/tasks.py"),
}

# أعضاء EventType المعرَّفة بلا أيّ مُصدِر في الشجرة. مفردات الحجز تتبع
# event_publish_contracts.yaml («محجوز بلا ناشر، لا نختلق منتِجاً»). عند إضافة مُصدِر
# لأحدها: انقله إلى _CATALOG بحقول حمولته من نداء الإصدار، فيفشل البند 2 هنا حتّى يُنقَل.
_RESERVED_NO_PRODUCER: dict[str, str] = {
    "DISPATCH_DECISION_RECORDED": "reserved, no producer: historical platform queue, writer retired",
    "DISPATCH_EXECUTION_RECORDED": "reserved, no producer: historical execution ledger, writer retired",
    "LIFECYCLE_TRANSITIONED": (
        "reserved, no producer: مقروء فقط في event_replay/field_timeline/event_upcasting"
    ),
    "NDVI_OBSERVATION": (
        "reserved, no producer: مقروء فقط في event_replay (remote_sensing.ndvi.observed)"
    ),
    "WEATHER_RAIN": "reserved, no producer: مقروء فقط في event_replay/yield_heuristics",
    "MOISTURE_LOW": "reserved, no producer: مقروء فقط في event_replay (weather.moisture.low)",
    "AI_ANOMALY_DETECTED": "reserved, no producer: مقروء فقط في event_replay",
    # قرار المالك 2026-11-14: «بدء» نشاط لا يُنفَّذ في أيّ مسار. المُخطَّط صار
    # ACTIVITY_RECORDED والمُنفَّذ *_COMPLETED (field_aggregate.activity_event_for)؛
    # event_replay يطوي ما بقي منها في المخزن تاريخيّاً، ولا مشترِك حيّ.
    "PLANTING_STARTED": (
        "reserved, no producer: مقروء فقط في event_replay (operation.planting.started)"
    ),
    "IRRIGATION_STARTED": (
        "reserved, no producer: مقروء فقط في event_replay (operation.irrigation.started)"
    ),
    "HARVEST_STARTED": (
        "reserved, no producer: مقروء فقط في event_replay (operation.harvest.started)"
    ),
}


def _iter_source_files():
    for path in sorted(_PLATFORM_ROOT.rglob("*.py")):
        rel = path.relative_to(_PLATFORM_ROOT)
        if rel.parts[0] == "tests" or path == _EVENT_BUS:
            continue
        yield path


def _callee_name(func: ast.expr) -> str:
    if isinstance(func, ast.Name):
        return func.id
    if isinstance(func, ast.Attribute):
        return func.attr
    return ""


def _is_event_type_ref(node: ast.expr) -> bool:
    return (isinstance(node, ast.Name) and node.id == "EventType") or (
        isinstance(node, ast.Attribute) and node.attr == "EventType"
    )


def _outbox_event_names(source: str, table: str) -> dict[str, int]:
    """اسم الحدث → سطر النداء، لكلّ نداء حرفيّ لدالّة في هذا الملفّ تُدرج `event_type` في الجدول."""
    tree = ast.parse(source)
    insert = re.compile(rf"INSERT\s+INTO\s+{re.escape(table)}\s*\(([^)]*)\)", re.IGNORECASE)
    writers: dict[str, int] = {}
    for func in ast.walk(tree):
        if not isinstance(func, ast.FunctionDef | ast.AsyncFunctionDef):
            continue
        params = [a.arg for a in (*func.args.posonlyargs, *func.args.args)]
        if "event_type" not in params:
            continue
        for call in (n for n in ast.walk(func) if isinstance(n, ast.Call)):
            sql = call.args[0] if call.args else None
            if not (isinstance(sql, ast.Constant) and isinstance(sql.value, str)):
                continue
            columns = insert.search(sql.value)
            if (
                columns
                and "event_type" in re.split(r"[\s,]+", columns.group(1))
                and any(isinstance(a, ast.Name) and a.id == "event_type" for a in call.args[1:])
            ):
                writers[func.name] = params.index("event_type")
    names: dict[str, int] = {}
    for call in (n for n in ast.walk(tree) if isinstance(n, ast.Call)):
        position = writers.get(_callee_name(call.func))
        if position is None:
            continue
        given = [a for i, a in enumerate(call.args) if i == position]
        given += [kw.value for kw in call.keywords if kw.arg == "event_type"]
        for node in given:
            if isinstance(node, ast.Constant) and isinstance(node.value, str):
                names[node.value] = call.lineno
    return names


def _relays_the_row_name(source: str) -> bool:
    """أفي الملفّ نداء `emit(event_type=EventType[<غير حرفيّ>])` — أي يُصدِر الاسم الذي في الصفّ؟"""
    return any(
        _callee_name(call.func) == "emit"
        and any(
            kw.arg == "event_type"
            and isinstance(kw.value, ast.Subscript)
            and _is_event_type_ref(kw.value.value)
            and not isinstance(kw.value.slice, ast.Constant)
            for kw in call.keywords
        )
        for call in ast.walk(ast.parse(source))
        if isinstance(call, ast.Call)
    )


def _relayed_owner_events() -> dict[str, list[str]]:
    """اسم الحدث → مواضع كتابته في outbox خدمة مالكة، إن كان مُرحِّله قائماً في المنصّة."""
    found: dict[str, list[str]] = {}
    for table, (service, relay) in _RELAYED_OUTBOXES.items():
        if not _relays_the_row_name((_PLATFORM_ROOT / relay).read_text(encoding="utf-8")):
            continue
        for path in sorted((_SERVICES_ROOT / service).rglob("*.py")):
            if "tests" in path.parts or path.name.startswith("test_"):
                continue
            rel = path.relative_to(_SERVICES_ROOT).as_posix()
            source = path.read_text(encoding="utf-8")
            for name, line in _outbox_event_names(source, table).items():
                found.setdefault(name, []).append(f"{rel}:{line}")
    return found


@lru_cache(maxsize=1)
def _emitted_members() -> dict[str, list[str]]:
    """اسم العضو → مواضع إصداره (path:line) في شجرة المنصّة خارج الاختبارات."""
    by_value = {m.value: name for name, m in EventType.__members__.items()}
    members = set(EventType.__members__)
    found: dict[str, list[str]] = {}

    def _hit(name: str | None, path: Path, node: ast.AST) -> None:
        if name in members:
            rel = path.relative_to(_PLATFORM_ROOT).as_posix()
            found.setdefault(name, []).append(f"{rel}:{node.lineno}")

    def _literal(node: ast.expr | None) -> str | None:
        if isinstance(node, ast.Constant) and isinstance(node.value, str):
            return by_value.get(node.value, node.value)
        return None

    for path in _iter_source_files():
        tree = ast.parse(path.read_text(encoding="utf-8"), filename=str(path))
        for node in ast.walk(tree):
            if isinstance(node, ast.Attribute) and _is_event_type_ref(node.value):
                _hit(node.attr, path, node)
            elif isinstance(node, ast.Subscript) and _is_event_type_ref(node.value):
                _hit(_literal(node.slice), path, node)
            elif isinstance(node, ast.Call):
                if _callee_name(node.func) == "_emit_domain_event":
                    if len(node.args) >= 3:
                        _hit(_literal(node.args[2]), path, node)
                    for kw in node.keywords:
                        if kw.arg == "event_type_name":
                            _hit(_literal(kw.value), path, node)
                for kw in node.keywords:
                    if kw.arg == "event_type":
                        _hit(_literal(kw.value), path, node)
    for name, places in _relayed_owner_events().items():
        if name in members:
            found.setdefault(name, []).extend(places)
    return found


# DATA-01 (ADR-0044): field-management-service owns field_tasks and writes these events to its own
# outbox in the task's transaction; the platform relays them (api/routers/tasks.py
# relay_after_owner_write, ``EventType[event["event_type"]]``). The producer is the owner's
# ``_outbox(conn, tenant, row, "NAME", ...)`` call, read here from the owner's source.
_OWNER_OUTBOX = _PLATFORM_ROOT.parent / "field-management-service" / "fm_task_authority.py"


@lru_cache(maxsize=1)
def _relayed_members() -> frozenset[str]:
    tree = ast.parse(_OWNER_OUTBOX.read_text(encoding="utf-8"))
    return frozenset(
        call.args[3].value
        for call in ast.walk(tree)
        if isinstance(call, ast.Call)
        and _callee_name(call.func) == "_outbox"
        and len(call.args) > 3
        and isinstance(call.args[3], ast.Constant)
    )


def test_the_platform_relays_what_the_task_owner_records():
    """The relayed events count as produced only while the platform's relay runs after each write."""
    assert _relayed_members() == {"TASK_CREATED", "TASK_UPDATED"}
    routers = _PLATFORM_ROOT / "api" / "routers"

    def awaited(name: str, callee: str) -> list[str]:
        """The functions of a router that await ``callee``, once per call."""
        tree = ast.parse((routers / name).read_text(encoding="utf-8"))
        return sorted(
            fn.name
            for fn in tree.body
            if isinstance(fn, ast.AsyncFunctionDef)
            for node in ast.walk(fn)
            if isinstance(node, ast.Await)
            and isinstance(node.value, ast.Call)
            and _callee_name(node.value.func) == callee
        )

    relayed = awaited("tasks.py", "relay_after_owner_write")
    assert len(relayed) == 2 and "create_weather_task" not in relayed, relayed
    # The weather plan writes its task through that one function and relays its event itself, after
    # its transaction: the lock equal requests wait for is not held during the relay.
    for callee in ("create_weather_task", "relay_after_owner_write"):
        assert awaited("weather.py", callee) == ["weather_create_task_from_operation_plan"]
    assert awaited("weather.py", "owner_create_task") == []


def test_scanner_sees_known_emitters_of_every_shape():
    """ضابط ضدّ الفحص الأجوف: الماسح يلتقط كلّ شكل إصدار قائم في الشجرة."""
    emitted = _emitted_members()
    # _emit_domain_event(conn, user, "NAME") في راوتر، وmain._emit_domain_event(conn, actor, ...)
    assert "FIELD_GEOMETRY_CHANGED" in emitted
    assert "AI_SUGGESTION" in emitted
    # EventBus.emit(event_type=EventType.NAME) و_emit(event_type=EventType.NAME.value)
    assert "TRUEUP_APPLIED" in emitted
    assert "IRRIGATION_RESERVATION_DISPATCH_REQUESTED" in emitted
    # outbox خدمة مالكة يُرحّله راوتر المنصّة
    assert _relayed_owner_events(), "لا حدث مقروء من _RELAYED_OUTBOXES"


_OWNER_SOURCE = """
async def write(conn, task, event_type, payload):
    await conn.execute(
        "INSERT INTO owner_outbox (task_id, event_type, payload) VALUES ($1, $2, $3)",
        task, event_type, payload,
    )

async def create(conn, task):
    await write(conn, task, "MADE", {})
    await write(conn, task, event_type="CHANGED", payload={})
"""


def test_outbox_scan_counts_only_names_written_to_that_table():
    """الاسم الظاهر في الملفّ لا يكفي: لا بدّ أن يبلغ عمود `event_type` في الجدول نفسه."""
    assert set(_outbox_event_names(_OWNER_SOURCE, "owner_outbox")) == {"MADE", "CHANGED"}
    assert _outbox_event_names(_OWNER_SOURCE, "other_outbox") == {}
    for broken in (
        _OWNER_SOURCE.replace("await write(", "await log("),  # لا أحد ينادي الكاتب
        _OWNER_SOURCE.replace("(task_id, event_type, payload)", "(task_id, payload)"),
        _OWNER_SOURCE.replace("task, event_type, payload,", "task, payload,"),
    ):
        assert broken != _OWNER_SOURCE
        assert _outbox_event_names(broken, "owner_outbox") == {}


def test_relay_scan_needs_an_emit_of_the_row_name():
    """outbox بلا مُرحِّل لا يُصدِر شيئاً في المنصّة، فلا يُحسَب مُصدِراً."""
    assert _relays_the_row_name('bus.emit(event_type=EventType[row["event_type"]])')
    assert not _relays_the_row_name('bus.emit(event_type=EventType["MADE"])')
    assert not _relays_the_row_name('kind = EventType[row["event_type"]]')


def test_every_event_type_member_is_catalogued_or_reserved():
    missing = sorted(
        name
        for name in EventType.__members__
        if name not in _CATALOG and name not in _RESERVED_NO_PRODUCER
    )
    assert not missing, (
        "أعضاء EventType بلا مدخل في api/event_catalog.py _CATALOG ولا في "
        f"_RESERVED_NO_PRODUCER: {missing}"
    )


def test_reserved_types_really_have_no_producer():
    emitted = _emitted_members()
    produced = {name: emitted[name] for name in _RESERVED_NO_PRODUCER if name in emitted}
    assert not produced, (
        "أنواع في _RESERVED_NO_PRODUCER لها مُصدِر فعليّ — انقلها إلى _CATALOG بحقول "
        f"حمولتها: {produced}"
    )


def test_catalogued_types_really_have_a_producer():
    """العكس: مدخل في _CATALOG بلا مُصدِر يُعلن حدثاً حيّاً لا يُصدَر — مكانه الحجز."""
    emitted = _emitted_members()
    unproduced = sorted(
        name for name in _CATALOG if name not in emitted and name not in _relayed_members()
    )
    assert not unproduced, (
        "أنواع في _CATALOG بلا أيّ مُصدِر في الشجرة — انقلها إلى _RESERVED_NO_PRODUCER "
        f"بسبب صريح حتّى يوجد منتِج حقيقيّ: {unproduced}"
    )


def test_reserved_entries_have_reasons_and_are_not_catalogued():
    for name, reason in _RESERVED_NO_PRODUCER.items():
        assert reason.startswith("reserved, no producer"), f"سبب الحجز ناقص لـ{name}"
        assert name not in _CATALOG, f"{name} مسجَّل ومحجوز معاً"


def test_no_catalog_or_reserved_name_outside_event_type():
    members = set(EventType.__members__)
    stale = sorted((set(_CATALOG) | set(_RESERVED_NO_PRODUCER)) - members)
    assert not stale, f"أسماء ليست أعضاء في EventType: {stale}"


def test_catalog_keys_match_entry_names():
    for key, ev in _CATALOG.items():
        assert ev.name == key, f"مفتاح {key} لا يطابق name={ev.name}"
