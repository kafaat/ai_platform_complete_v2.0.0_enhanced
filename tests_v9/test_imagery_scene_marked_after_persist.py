"""G13 — المشهد يُعلَّم «معالَجاً» بعد حفظ مؤشّراته، لا قبله.

قبل الإصلاح كان ``_scan_one`` يضبط ``last_image_id`` ثمّ يُطلق المؤشّرات (التي تبتلع كلّ
فشل) ثمّ يحفظ الحقل بالمعرّف الجديد. فعطلٌ عابر بين التعليم والحفظ (هنا: فشل كتابة NDVI
في القاعدة) يجعل الدورة التالية ترى المعرّف نفسه فتتخطّاه ⇒ لا NDVI حتّى المشهد التالي
(~٥ أيّام). يحقن الاختبار عطل حفظ اللقطة ويقيس بقاء المشهد والمؤشرات قابلين للحفظ معًا.
"""

from __future__ import annotations

import asyncio
import os
import sys

import pytest

pytestmark = pytest.mark.unit

ROOT = os.path.join(os.path.dirname(__file__), "..")
CORE = os.path.join(ROOT, "services/sahool-platform")

SCENE = {
    "item_id": "S2-scene-1",
    "datetime": "2026-10-12T08:00:00Z",
    "raster_url": "https://example.invalid/seven-band.tif",
}


@pytest.fixture(scope="module")
def core_on_path():
    if CORE not in sys.path:
        sys.path.insert(0, CORE)
    pytest.importorskip("fastapi")


class _Store:
    """Record successful atomic snapshots and simulate a transient write failure."""

    def __init__(self, *, failed_writes: int = 0):
        self.failed_writes = failed_writes
        self.row: dict = {"last_image_id": None, "last_ndvi_mean": None}

    async def persist_field(self, tf) -> bool:
        if self.failed_writes > 0:
            self.failed_writes -= 1
            return False
        self.row["last_image_id"] = tf.last_image_id
        self.row["last_ndvi_mean"] = tf.last_ndvi_mean
        return True


def _wire(monkeypatch, db):
    from api import imagery_automation as mod

    async def search(**_kw):
        return {"items": [SCENE]}

    async def batch(*, tenant_id, payload, **_kw):
        return {"job_id": "batch-1", "status": "completed"}

    async def result(job_id, *, tenant_id):
        values = {"batch-1_ndvi": 0.61, "batch-1_ndmi": 0.2, "batch-1_msi": 0.9}
        return {
            "stats": {"mean": values[job_id], "valid_pixels": 100},
            "evidence": {"sufficient": True},
        }

    monkeypatch.setattr(mod, "search_imagery_scenes", search)
    monkeypatch.setattr(mod, "process_indicator_batch", batch)
    monkeypatch.setattr(mod, "get_job_result", result)
    ia = mod.ImageryAutomation()
    monkeypatch.setattr(ia, "_persist_field", db.persist_field)
    tf = mod.TrackedField(field_id="f1", bbox=[44.0, 15.0, 44.1, 15.1], tenant_id="t1")
    ia._fields["f1"] = tf
    return ia, tf


def _scan(ia, tf):
    return asyncio.run(ia._scan_one("f1", tf, "2026-10-01", "2026-10-14", asyncio.Semaphore(1)))


def test_transient_ndvi_write_failure_does_not_mark_the_scene_processed(core_on_path, monkeypatch):
    db = _Store(failed_writes=1)
    ia, tf = _wire(monkeypatch, db)

    first = _scan(ia, tf)
    assert first == (False, "SceneStateNotPersisted"), "الفشل العابر يجب أن يُعَدّ فشلاً"
    assert tf.last_image_id is None, "عُلِّم المشهد معالَجاً قبل حفظ NDVI"
    assert db.row["last_image_id"] is None, "المعرّف وصل القاعدة بلا NDVI ⇒ لن يُعاد"
    assert db.row["last_ndvi_mean"] is None
    assert tf.pending_scene_state is not None

    # الدورة التالية: العطل زال ⇒ القيمة تُحفَظ ثمّ يُعلَّم المشهد.
    second = _scan(ia, tf)
    assert second == (True, None)
    assert db.row["last_ndvi_mean"] == 0.61, "NDVI ضاع حتّى المشهد التالي (~٥ أيّام)"
    assert db.row["last_image_id"] == "S2-scene-1"
    assert tf.last_image_id == "S2-scene-1"
    assert tf.pending_scene_id is None and tf.pending_scene_attempts == 0

    # وبعدها لا إعادة معالجة.
    assert _scan(ia, tf) == (False, None)


def test_retries_are_bounded_then_the_scene_is_marked(core_on_path, monkeypatch):
    """مشهد معطوب دائماً لا يُعاد بلا نهاية: بعد السقف يُعلَّم معالَجاً بلا قيم."""
    monkeypatch.setenv("IMAGERY_SCENE_MAX_ATTEMPTS", "2")
    from unittest.mock import AsyncMock

    db = _Store()
    ia, tf = _wire(monkeypatch, db)
    monkeypatch.setattr(ia, "_fetch_index_mean", AsyncMock(side_effect=RuntimeError("unavailable")))

    assert _scan(ia, tf) == (False, "IndicatorsNotPersisted")
    assert tf.last_image_id is None
    assert _scan(ia, tf) == (True, "IndicatorsNotPersisted")
    assert tf.last_image_id == "S2-scene-1"
    assert db.row["last_image_id"] == "S2-scene-1"
    assert db.row["last_ndvi_mean"] is None, "لا قيمة مُختلَقة عند الاستسلام"
    assert tf.check_errors == 2
    assert _scan(ia, tf) == (False, None)


def test_batch_timeout_leaves_the_scene_retryable(core_on_path, monkeypatch):
    """دفعة لم تكتمل ضمن الميزانيّة: التعليق يَعِد «تُعاد المحاولة في الدورة التالية»."""
    from api import imagery_automation as mod

    db = _Store()
    ia, tf = _wire(monkeypatch, db)

    async def pending_batch(*, tenant_id, payload, **_kw):
        return {"job_id": "batch-1", "status": "pending"}

    async def still_running(job_id, *, tenant_id=None, **_kw):
        return {"job_id": job_id, "status": "processing"}

    monkeypatch.setattr(mod, "process_indicator_batch", pending_batch)
    monkeypatch.setattr(mod, "get_job_status", still_running)
    monkeypatch.setenv("IMAGERY_BATCH_WAIT_BUDGET_S", "0.001")
    monkeypatch.setenv("IMAGERY_BATCH_POLL_INTERVAL_S", "0.05")

    assert _scan(ia, tf) == (False, "IndicatorsNotPersisted")
    assert tf.last_image_id is None and db.row["last_image_id"] is None


def test_failed_scene_state_write_retries_without_relaunching_indicators(core_on_path, monkeypatch):
    from datetime import UTC, datetime
    from unittest.mock import AsyncMock

    from api import imagery_automation as mod

    ia, tf = _wire(monkeypatch, _Store())
    recent = {**SCENE, "datetime": datetime.now(UTC).isoformat()}
    search = AsyncMock(return_value={"items": [recent]})
    indicators = AsyncMock(return_value=True)
    persist = AsyncMock(side_effect=[False, True])
    monkeypatch.setattr(mod, "search_imagery_scenes", search)
    monkeypatch.setattr(ia, "_trigger_indicators", indicators)
    monkeypatch.setattr(ia, "_persist_field", persist)

    first = asyncio.run(ia.scan_all())
    assert first["errors"] == ["f1: SceneStateNotPersisted"]
    assert tf.pending_scene_state is not None
    assert tf.new_images_found == 0
    second = asyncio.run(ia.scan_all())
    assert second["scanned"] == 1 and second["failed"] == 0
    assert second["new_images"] == 1
    assert tf.pending_scene_state is None
    assert tf.last_image_id == SCENE["item_id"]
    assert tf.new_images_found == 1
    assert persist.await_count == 2
    search.assert_awaited_once()
    indicators.assert_awaited_once()


def test_registration_change_discards_the_unsaved_scene(core_on_path, monkeypatch):
    from unittest.mock import AsyncMock

    ia, tf = _wire(monkeypatch, _Store())
    monkeypatch.setattr(ia, "_trigger_indicators", AsyncMock(return_value=True))
    persist = AsyncMock(return_value=False)
    monkeypatch.setattr(ia, "_persist_field", persist)
    assert _scan(ia, tf) == (False, "SceneStateNotPersisted")

    ia.register_field("f1", [44.0, 15.0, 44.2, 15.2], tenant_id="t2")
    replacement = ia._fields["f1"]
    assert replacement.pending_scene_state is None
    assert replacement.last_image_id is None
    assert asyncio.run(ia._persist_scanned_scene(tf)) == (False, None)
    persist.assert_awaited_once()


@pytest.mark.parametrize("bad_date", ["not-a-date", "2026-12-17garbage"])
def test_invalid_capture_does_not_block_a_later_scene(core_on_path, monkeypatch, bad_date):
    from unittest.mock import AsyncMock

    from api import imagery_automation as mod

    ia, tf = _wire(monkeypatch, _Store())
    search = AsyncMock(
        side_effect=[
            {"items": [{**SCENE, "datetime": bad_date}]},
            {"items": [{**SCENE, "datetime": "2026-W51T12:30:00Z"}]},
        ]
    )
    monkeypatch.setattr(mod, "search_imagery_scenes", search)
    assert _scan(ia, tf) == (False, "InvalidSceneDate")
    assert tf.pending_scene_state is None
    assert _scan(ia, tf) == (True, None)
    assert tf.last_image_id == SCENE["item_id"]
    assert mod._coerce_pg_date(tf.last_image_date).isoformat() == "2026-12-14"
