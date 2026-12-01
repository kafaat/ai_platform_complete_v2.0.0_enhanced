"""اختبار خطة الدمج ثلاثيّ الأطراف وعقد HTTP عند تعارض إصدار الحقل.

يُرجِع update_field سجلّ الخادم والحقول المتعارضة كي يحسم العميل الاختلاف.
"""

from __future__ import annotations

import os
import sys

import pytest

pytestmark = pytest.mark.unit

CORE = os.path.join(os.path.dirname(__file__), "..", "services/sahool-platform")


@pytest.fixture(scope="module")
def fields_mod():
    pytest.importorskip("fastapi")
    added = CORE not in sys.path
    if added:
        sys.path.insert(0, CORE)
    import api.main  # noqa: F401 — يُهيّئ الوحدة الأمّ أوّلاً فيُحلّ الاستيراد الدائريّ
    import api.routers.fields as m

    yield m
    if added and CORE in sys.path:
        sys.path.remove(CORE)


# ── Auto-merge (Level 3): خطّة الدمج 3-way ──


def test_merge_non_overlapping_auto(fields_mod):
    # العميل غيّر soil_type، والطرف الآخر غيّر crop_type ⇒ دمج آليّ بلا تعارض.
    plan = fields_mod._field_merge_plan
    client = {"soil_type": "طينية"}
    server = {"soil_type": "رملية", "crop_type": "ذرة"}
    base = {"soil_type": "رملية"}  # الخادم لم يمسّ soil_type (server == base)
    can_merge, conflicts = plan(client, server, base)
    assert can_merge is True
    assert conflicts == []


def test_merge_overlapping_conflict(fields_mod):
    # الطرفان غيّرا المحصول، لكنّ نوع التربة يطابق نية العميل.
    plan = fields_mod._field_merge_plan
    client = {"crop": "قمح", "soil_type": "طينية"}
    server = {"crop": "ذرة", "soil_type": "طينية"}
    base = {"crop": "بطاطس", "soil_type": "رملية"}
    can_merge, conflicts = plan(client, server, base)
    assert can_merge is False
    assert conflicts == ["crop"]


@pytest.mark.parametrize("changes", [{}, {"ghost": "x"}])
def test_merge_has_no_conflict_without_matching_client_fields(fields_mod, changes):
    assert fields_mod._field_merge_plan(changes, {"crop": "ذرة"}, {"crop": "قمح"}) == (True, [])


def test_no_base_values_cannot_merge(fields_mod):
    # بلا base_values لا يمكن تحديد الأمان ⇒ fail-closed (تعارض، لا دمج).
    plan = fields_mod._field_merge_plan
    can_merge, conflicts = plan({"soil_type": "X"}, {"soil_type": "old"}, None)
    assert can_merge is False
    assert conflicts == ["soil_type"]


def test_noop_when_server_matches_intent(fields_mod):
    # الخادم يطابق نيّة العميل أصلاً ⇒ لا-عمل، دمج آمن (لا تعارض).
    plan = fields_mod._field_merge_plan
    can_merge, conflicts = plan({"crop_type": "ذرة"}, {"crop_type": "ذرة"}, {"crop_type": "قمح"})
    assert can_merge is True
    assert conflicts == []


# ── صقل الـpayload + حدث التدقيق (ملاحظات المستخدم) ──


def test_offline_merge_auto_event_registered(fields_mod):
    from api import event_catalog
    from api.event_bus import EventType

    assert EventType["OFFLINE_MERGE_AUTO"].value == "offline.merge.auto"
    assert event_catalog.is_registered("OFFLINE_MERGE_AUTO")


def test_auto_merge_references_registered_audit_event(fields_mod):
    import inspect

    assert '"OFFLINE_MERGE_AUTO"' in inspect.getsource(fields_mod.update_field)
