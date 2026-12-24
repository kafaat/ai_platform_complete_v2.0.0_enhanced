"""التنبيهات تصبح تفاعليّة: create_alert/acknowledge_alert يُصدران أحداثاً.

سدّ فجوة كشفها تدقيق CDES: التنبيهات كانت تُكتب في القاعدة دون حدث، فلا يتفاعل
المستهلكون (وكيل الإشعارات يستهلك sahool.events.>) إلّا بمسح دوريّ. هنا نثبّت:
نوعا الحدث مُعرَّفان، وأنّ النقطتين تُصدرانهما (فحص تعاقُد على المصدر، بلا قاعدة).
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
    # أينما استقرّ المعالِج (نقطتا التنبيهات نُقلتا إلى api/routers/alerts.py).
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


def test_alert_event_types_defined(core_on_path):
    from api.event_bus import EventType

    assert EventType["ALERT_CREATED"].value == "alert.created"
    assert EventType["ALERT_ACKNOWLEDGED"].value == "alert.acknowledged"


def test_create_alert_emits_alert_created():
    body = _func_src("create_alert")
    assert "ALERT_CREATED" in body, "إنشاء التنبيه لا يُصدِر ALERT_CREATED"
    # الإصدار قبل/مع منطق الحالة، داخل تهيئة المعاملة (يقع بعد INSERT).
    assert body.index("INSERT INTO alerts") < body.index("ALERT_CREATED")


def test_acknowledge_alert_emits_acknowledged():
    body = _func_src("acknowledge_alert")
    assert "ALERT_ACKNOWLEDGED" in body, "إقرار التنبيه لا يُصدِر ALERT_ACKNOWLEDGED"
    # الإصدار محروس بوجود الصفّ (لا إصدار لتنبيه غير موجود/خارج المستأجِر).
    lines = body.splitlines()
    ev_idx = next(i for i, ln in enumerate(lines) if "ALERT_ACKNOWLEDGED" in ln)
    guarded = any(
        ln.strip() == "if row is not None:"
        and (len(ln) - len(ln.lstrip())) < (len(lines[ev_idx]) - len(lines[ev_idx].lstrip()))
        for ln in lines[:ev_idx]
    )
    assert guarded, "ALERT_ACKNOWLEDGED ليس داخل حارس `if row is not None`"


def test_a_repeated_acknowledgement_emits_no_second_event():
    """OUTBOX-EVENT-INTEGRITY-01 removed the same-day payload dedup in emit_event; the
    acknowledgement's identity is the transition itself, so only a real change emits."""
    body = _func_src("acknowledge_alert")
    assert "prev.status AS previous_status" in body and "FOR UPDATE" in body
    lines = body.splitlines()
    ev_idx = next(i for i, ln in enumerate(lines) if "ALERT_ACKNOWLEDGED" in ln)
    guard = [
        ln
        for ln in lines[:ev_idx]
        if ln.strip() == 'if row["previous_status"] != "acknowledged":'
        and (len(ln) - len(ln.lstrip())) < (len(lines[ev_idx]) - len(lines[ev_idx].lstrip()))
    ]
    assert guard, "a repeated acknowledgement would emit ALERT_ACKNOWLEDGED again"
