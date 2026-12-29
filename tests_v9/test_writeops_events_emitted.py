"""إكمال تغطية الأحداث لنقاط الكتابة (CDES P0-2): مهامّ/مزارع/جداول ريّ.

سدّ فجوة من تدقيق CDES: نقاط كتابة كانت تُحدِّث القاعدة دون حدث، فلا يتفاعل
المستهلكون (وكيل الإشعارات يبثّ sahool.events.> للواجهة حيّاً). يثبّت: أنواع
الأحداث مُعرَّفة، وأنّ كلّ نقطة تُصدِر حدثها — فحص تعاقُد على المصدر (بلا قاعدة).
"""

from __future__ import annotations

import os
import re
import sys

import pytest

pytestmark = pytest.mark.unit  # CI يشغّل -m unit؛ بلا الوسم لا يُنفَّذ

ROOT = os.path.join(os.path.dirname(__file__), "..")
CORE = os.path.join(ROOT, "services/sahool-platform")
MAIN = os.path.join(CORE, "api", "main.py")
ROUTERS = os.path.join(CORE, "api", "routers")


@pytest.fixture(scope="module")
def core_on_path():
    if CORE not in sys.path:
        sys.path.insert(0, CORE)
    pytest.importorskip("fastapi")


def _func_src(name: str) -> str:
    # المعالِجات قد تكون في main.py أو في وحدات routers بعد تفكيك monolith (P0).
    # نبحث في main.py أوّلاً ثمّ في كلّ ملفّات routers — فحص التعاقُد يبقى صحيحاً
    # أينما استقرّ المعالِج.
    sources = [MAIN]
    if os.path.isdir(ROUTERS):
        sources += [
            os.path.join(ROUTERS, f) for f in sorted(os.listdir(ROUTERS)) if f.endswith(".py")
        ]
    needle = f"async def {name}("
    for path in sources:
        with open(path, encoding="utf-8") as f:
            src = f.read()
        start = src.find(needle)
        if start == -1:
            continue
        nxt = re.search(r"\n(?:@\w|async def |def |class )", src[start + 1 :])
        end = (start + 1 + nxt.start()) if nxt else len(src)
        return src[start:end]
    raise AssertionError(f"لم يُعثر على المعالِج `{name}` في main.py ولا في routers/")


def test_writeop_event_types_defined(core_on_path):
    from api.event_bus import EventType

    assert EventType["TASK_UPDATED"].value == "task.updated"
    assert EventType["FARM_CREATED"].value == "farm.created"
    assert EventType["IRRIGATION_SCHEDULE_CREATED"].value == "irrigation.schedule.created"


def test_update_task_emits_task_updated():
    """DATA-01 PR-2: the platform delegates the update to the owner of field_tasks, and the owner
    writes TASK_UPDATED in its outbox only when a row changed (relayed into events)."""
    body = _func_src("update_task")
    assert "owner_update_task(" in body and '"TASK_UPDATED"' not in body
    path = os.path.join(ROOT, "services", "field-management-service", "fm_task_authority.py")
    with open(path, encoding="utf-8") as handle:
        owner = handle.read()
    store = owner.split("async def store_update(", 1)[1].split("\nasync def ", 1)[0]
    lines = store.splitlines()
    ev = next(i for i, ln in enumerate(lines) if '"TASK_UPDATED"' in ln)
    assert any(
        ln.strip() == "if row is not None:"
        and (len(ln) - len(ln.lstrip())) < (len(lines[ev]) - len(lines[ev].lstrip()))
        for ln in lines[:ev]
    ), "TASK_UPDATED ليس داخل حارس `if row is not None`"


def test_create_farm_emits_farm_created():
    body = _func_src("create_farm")
    assert "FARM_CREATED" in body, "إنشاء المزرعة لا يُصدِر FARM_CREATED"
    assert body.index("field_commands.create_farm(") < body.index("FARM_CREATED")
    path = os.path.join(ROOT, "services", "field-management-service", "field_commands", "fields.py")
    with open(path, encoding="utf-8") as handle:
        store = handle.read().split("async def create_farm(", 1)[1].split("\nasync def ", 1)[0]
    assert "INSERT INTO farms" in store


def test_create_schedule_emits_schedule_created():
    body = _func_src("create_schedule")
    assert "IRRIGATION_SCHEDULE_CREATED" in body, "إنشاء جدول الريّ لا يُصدِر الحدث"
    assert body.index("INSERT INTO irrigation_schedules") < body.index(
        "IRRIGATION_SCHEDULE_CREATED"
    )
