"""IMAGERY-SCAN-SERIAL-WAIT-01 — الكنسة تفحص الحقول بتزامن محدود لا بالتتابع.

كان ``scan_all`` يمرّ على الحقول تسلسليّاً، وهو مقبول حين كان العمل لكلّ حقل نداءً أو
نداءين. بعد SPECTRAL-COLLECTOR-ASYNC-RACE-01 صار كلّ حقل بصورة جديدة **ينتظر اكتمال
دفعته** حتّى ``IMAGERY_BATCH_WAIT_BUDGET_S`` (افتراض ١٢٠ث)، و``load_from_db`` يجلب حقول
كلّ المستأجرين بلا ``LIMIT`` ⇒ أسوأ حالة للدورة = عدد الحقول × الميزانيّة.

الجدولة لا تضع مهلة على المهمّة (``scheduler.py:122`` ينتظر انتهاءها ثمّ ينام)، فالأثر
**انزياح دورة** لا تداخل ولا تعليق — لكنّه انزياح ينمو خطّيّاً بعدد الحقول. العلاج هو
نفسه المُطبَّق في ``GAP-B1-ALLFIELDS-SEQ``: ``gather`` بتزامن محدود بـ``Semaphore``.

التكذيب هنا **سلوكيّ لا شكليّ**: لا يُفتَّش عن ``gather`` في المصدر (فحصٌ كهذا يمرّ على
كود يستدعيها ولا يتزامن). بل تُمسَك ذروة التوازي المُقاسة أثناء تنفيذ حقيقيّ — إعادة
الحلقة تسلسليّةً تجعل الذروة ١ فتسقط الاختبارات.

ويُفحَص ما كان يمكن أن يكسره التزامن: عزل فشل الحقل · حتميّة ترتيب ``errors`` (``gather``
يُرجِع بترتيب الدخل لا الإتمام) · صدق العدّادات · واحترام السقف نفسه.
"""

from __future__ import annotations

import asyncio
import os
import sys

import pytest

pytestmark = pytest.mark.unit  # CI يشغّل -m unit؛ بلا الوسم لا يُنفَّذ

ROOT = os.path.join(os.path.dirname(__file__), "..")
CORE = os.path.join(ROOT, "services/sahool-platform")


def _env_can_hold(value: str) -> bool:
    """هل يستطيع متغيّر بيئة على هذه المنصّة حمل هذه القيمة؟

    `os.environ` يُرمّز بترميز نظام الملفّات؛ تحت لغة C هو ASCII، فإسنادُ قيمة عربيّة
    يرفع `UnicodeEncodeError` قبل أن تصل الشيفرة المفحوصة. القياس بالمحاولة لا بتخمين
    اسم الترميز.
    """
    try:
        value.encode(sys.getfilesystemencoding())
    except UnicodeEncodeError:
        return False
    return True


@pytest.fixture(scope="module")
def core_on_path():
    if CORE not in sys.path:
        sys.path.insert(0, CORE)
    pytest.importorskip("fastapi")


class _ConcurrencyProbe:
    """يقيس ذروة التوازي الفعليّة أثناء البحث عن المشاهد.

    ``search_imagery_scenes`` هي أوّل نداء شبكيّ لكلّ حقل، فذروة المتزامنين فيها هي
    ذروة الكنسة. ``asyncio.sleep(0)`` يُسلّم الحلقة فيُتاح للأقران الدخول — بدونه قد
    تُنهي المهمّة عملها قبل أن تبدأ التالية فتبدو ذروةٌ ١ ولو كان التزامن سليماً.
    """

    def __init__(self, *, failing: set[str] | None = None):
        self.active = 0
        self.peak = 0
        self.seen: list[str] = []
        self._failing = failing or set()

    async def search(self, *, bbox, datetime_start, datetime_end, limit=5):
        self.active += 1
        self.peak = max(self.peak, self.active)
        try:
            for _ in range(4):
                await asyncio.sleep(0)
            scene = f"S2_{bbox[0]}"
            self.seen.append(scene)
            if scene in self._failing:
                raise RuntimeError("مزوّد غير متاح")
            return {
                "items": [
                    {
                        "id": scene,
                        "datetime": "2026-06-10T08:00:00Z",
                        "raster_url": "https://example.invalid/s.tif",
                    }
                ]
            }
        finally:
            self.active -= 1


def _wire(monkeypatch, probe, *, concurrency="8"):
    """يعزل الكنسة عن كلّ ما هو خارجها: البحث مُقاس، والمؤشّرات/الإدامة معطَّلة."""
    from api import imagery_automation as ia

    # مُرقَّعتان على الصنف ⇒ تستقبلان ``self`` أيضاً.
    async def _noop_indicators(self, tf, image):
        return None

    async def _noop_persist(self, tf):
        return None

    monkeypatch.setattr(ia, "search_imagery_scenes", probe.search)
    monkeypatch.setattr(ia.ImageryAutomation, "_trigger_indicators", _noop_indicators)
    monkeypatch.setattr(ia.ImageryAutomation, "_persist_field", _noop_persist)
    monkeypatch.setenv("IMAGERY_SCAN_CONCURRENCY", concurrency)


def _automation(n_fields: int):
    from api.imagery_automation import ImageryAutomation, TrackedField

    ia = ImageryAutomation()
    for i in range(n_fields):
        ia._fields[f"fld_{i}"] = TrackedField(
            field_id=f"fld_{i}",
            bbox=[float(i), 15.0, float(i) + 0.1, 15.1],
            tenant_id="t1",
        )
    return ia


@pytest.mark.asyncio
async def test_fields_are_scanned_concurrently_not_one_after_another(core_on_path, monkeypatch):
    """التكذيب الأساسيّ: إعادة الحلقة تسلسليّةً تجعل الذروة ١ فيسقط هذا الاختبار."""
    probe = _ConcurrencyProbe()
    _wire(monkeypatch, probe, concurrency="8")
    ia = _automation(8)

    result = await ia.scan_all()

    assert probe.peak > 1, "الحقول ما تزال تُفحَص بالتتابع — زمن الجدار = مجموع الحقول"
    assert result["scanned"] == 8
    assert result["new_images"] == 8
    assert result["failed"] == 0


@pytest.mark.asyncio
async def test_concurrency_never_exceeds_the_configured_ceiling(core_on_path, monkeypatch):
    """السقف حدٌّ فعليّ لا نيّة: ٢٠ حقلاً بسقف ٣ لا يتجاوز ٣ متزامنين قطّ.

    بلا سقف يتحوّل الإصلاح إلى عطل آخر: ٢٠ ألف حقل تعني ٢٠ ألف نداء متزامن على
    raster-service.
    """
    probe = _ConcurrencyProbe()
    _wire(monkeypatch, probe, concurrency="3")
    ia = _automation(20)

    await ia.scan_all()

    assert probe.peak <= 3
    assert probe.peak > 1


@pytest.mark.asyncio
async def test_one_failing_field_does_not_sink_the_others(core_on_path, monkeypatch):
    """العزل الذي كانت الحلقة التسلسليّة تضمنه بـtry/except يبقى مضموناً تحت gather."""
    probe = _ConcurrencyProbe(failing={"S2_2.0", "S2_5.0"})
    _wire(monkeypatch, probe)
    ia = _automation(8)

    result = await ia.scan_all()

    assert result["scanned"] == 8
    assert result["failed"] == 2
    assert result["new_images"] == 6
    assert ia._fields["fld_2"].check_errors == 1
    assert ia._fields["fld_7"].check_errors == 0


@pytest.mark.asyncio
async def test_error_list_follows_field_order_not_completion_order(core_on_path, monkeypatch):
    """حتميّة: ``gather`` يُرجِع بترتيب الدخل، فتبقى ``errors`` مستقرّة بين التشغيلات.

    لولا ذلك لصار ``errors[:10]`` عيّنةً عشوائيّة من الفشل — تقريراً يتغيّر بلا تغيّر
    في النظام.
    """
    probe = _ConcurrencyProbe(failing={"S2_1.0", "S2_4.0", "S2_6.0"})
    _wire(monkeypatch, probe)
    ia = _automation(8)

    result = await ia.scan_all()

    assert [e.split(":")[0] for e in result["errors"]] == ["fld_1", "fld_4", "fld_6"]


@pytest.mark.asyncio
async def test_skipped_fields_are_not_scanned_and_never_reach_the_network(
    core_on_path, monkeypatch
):
    """حارس الكادينس يسبق التزامن: الحقل غير المستحقّ لا يُفتَح له مسار أصلاً."""
    from datetime import UTC, datetime

    probe = _ConcurrencyProbe()
    _wire(monkeypatch, probe)
    ia = _automation(4)
    ia._fields["fld_0"].last_image_date = datetime.now(UTC).isoformat()
    ia._fields["fld_1"].last_image_date = datetime.now(UTC).isoformat()

    result = await ia.scan_all()

    assert result["skipped"] == 2
    assert result["scanned"] == 2
    assert len(probe.seen) == 2


@pytest.mark.asyncio
async def test_no_tracked_fields_still_touches_nothing(core_on_path, monkeypatch):
    """الصدق القائم محفوظ: لا حقول ⇒ لا ضرب لـraster-service."""
    probe = _ConcurrencyProbe()
    _wire(monkeypatch, probe)
    ia = _automation(0)

    result = await ia.scan_all()

    assert result["scanned"] == 0
    assert probe.seen == []


@pytest.mark.asyncio
async def test_cancellation_propagates_and_is_not_recorded_as_a_field_failure(
    core_on_path, monkeypatch
):
    """الإلغاء إشارة تحكّم لا عطل — و``return_exceptions=True`` يلتقط ``BaseException``.

    بلا إعادة الرمي كان إيقاف الخدمة يُسجَّل «فشل فحص N حقلاً» وتمضي الكنسة إلى نهايتها
    بدل أن تنتهي: ابتلاعُ إشارة وإعادة تسميتها عطلاً — وهو النمط الذي تُصفّيه
    SILENT-EXCEPTION-HANDLERS-11-01 نفسها.
    """
    from api import imagery_automation as ia_mod

    probe = _ConcurrencyProbe()
    _wire(monkeypatch, probe)

    async def _cancelled(self, field_id, tf, start, end, semaphore):
        raise asyncio.CancelledError

    monkeypatch.setattr(ia_mod.ImageryAutomation, "_scan_one", _cancelled)
    ia = _automation(3)

    with pytest.raises(asyncio.CancelledError):
        await ia.scan_all()


@pytest.mark.asyncio
async def test_concurrency_floor_is_one_never_zero(core_on_path, monkeypatch):
    """صفر يعني ``Semaphore`` لا يُفتَح أبداً — تعليقاً تامّاً، لا «بلا حدّ»."""
    from api import imagery_automation as ia_mod

    monkeypatch.setenv("IMAGERY_SCAN_CONCURRENCY", "0")
    assert ia_mod._scan_concurrency() == 1
    monkeypatch.setenv("IMAGERY_SCAN_CONCURRENCY", "-5")
    assert ia_mod._scan_concurrency() == 1
    monkeypatch.setenv("IMAGERY_SCAN_CONCURRENCY", "not-a-number")
    assert ia_mod._scan_concurrency() == 8
    # القيمة العربيّة تبقى مقصودة — المُشغّل قد يكتبها — لكنّ `os.environ` يُرمّز
    # بترميز نظام الملفّات، وهو ASCII تحت لغة C؛ فلا يمكن للمتغيّر أن يحملها أصلاً.
    # هذا حدّ نظام تشغيل لا عيب شيفرة، فيُشترَط بقدرة المنصّة عليه بدل أن يُحذف أو
    # يُسقِط السويت على محطّة بلغة غير UTF-8.
    if _env_can_hold("ليس رقماً"):
        monkeypatch.setenv("IMAGERY_SCAN_CONCURRENCY", "ليس رقماً")
        assert ia_mod._scan_concurrency() == 8


@pytest.mark.asyncio
async def test_disabled_wait_is_counted_in_its_own_bucket(core_on_path, monkeypatch):
    """ميزانيّة صفر تُعَدّ ``disabled`` لا ``terminal``: لم يُتحقَّق من شيء.

    وبلا عدّاد أصلاً كان مجموع ``batch_waits`` أقلّ من عدد الدفعات بلا تفسير — ثقب في
    عدّادات حجّتها الأولى أنّ ما لا يُقاس يعود صمتاً بشكل آخر.
    """
    from api.imagery_automation import ImageryAutomation, TrackedField

    monkeypatch.setenv("IMAGERY_BATCH_WAIT_BUDGET_S", "0")
    ia = ImageryAutomation()
    tf = TrackedField(field_id="fld_1", bbox=[44.0, 15.0, 44.1, 15.1], tenant_id="t1")

    assert await ia._await_batch_terminal(tf, {"job_id": "jb1", "status": "pending"}) is True

    waits = ia.status()["batch_waits"]
    assert waits["disabled"] == 1
    assert waits["terminal"] == 0
    assert waits["timed_out"] == 0
    assert waits["unknown"] == 0


# ─── القيم المعتمَدة بعد الكنسة: ما تجيب به خدمة الصور، وما يحدث حين لا تجيب ───


def _image(**changed):
    image = {
        "real_data": True,
        "field_id": "f1",
        "index": "ndvi",
        "grid": [[0.5, 0.5], [0.5, 0.5]],
        "stats": {"mean": 0.5},
        "grid_identity": {"geometry_revision": 3},
        "indicator_product": {
            "quality_gate_passed": True,
            "estimated": False,
            "provenance": {"acquisition_datetime": "2026-12-10T08:00:00Z"},
        },
    }
    return {**image, **changed}


def test_only_a_finite_observed_number_is_an_approved_mean(core_on_path):
    from datetime import date

    from api.raster_service_client import approved_field_mean

    def mean(image):
        return approved_field_mean(image, field_id="f1", index="ndvi")

    assert mean(_image()) == (0.5, date(2026, 12, 10), 3)
    product = _image()["indicator_product"]
    for refused in (
        _image(indicator_product={**product, "estimated": True}),
        _image(indicator_product={**product, "quality_gate_passed": None}),
        _image(indicator_product={**product, "provenance": {}}),
        *(_image(stats={"mean": m}) for m in (float("nan"), float("inf"), True, None, "0.5")),
        _image(stats=None),
        None,
    ):
        assert mean(refused) is None, refused


@pytest.mark.parametrize(("ahead", "kept"), [(0, True), (1, True), (2, False)])
async def test_a_mean_dated_ahead_is_not_shown(core_on_path, monkeypatch, ahead, kept):
    """Raster's clock may be a day ahead; later than that would keep every real image out."""
    from datetime import date, timedelta

    from api import imagery_automation as imagery

    day = date.today() + timedelta(days=ahead)
    product = {**_image()["indicator_product"], "provenance": {"acquisition_datetime": f"{day}"}}

    async def grid(*_args, index, **_kwargs):
        return _image(index=index, indicator_product=product)

    monkeypatch.setattr(imagery, "get_indicator_grid", grid)
    field = imagery.TrackedField(field_id="f1", bbox=[44, 15, 45, 16], tenant_id="t")
    shown = await imagery.ImageryAutomation()._shown_mean(field, "ndmi", [])
    assert shown == ((0.5, day, 3) if kept else None)


async def test_an_answer_ends_the_count_of_requests_without_one(core_on_path, monkeypatch, caplog):
    from datetime import date, timedelta

    import httpx
    from api import imagery_automation as imagery
    from api import raster_service_client as client
    from fastapi import HTTPException

    worker = imagery.ImageryAutomation()
    field = imagery.TrackedField(field_id="f1", bbox=[44, 15, 45, 16], tenant_id="t")
    unreached: list[str] = []
    nothing = {"last_ndvi_mean": None, "last_ndvi_date": None, "revision": 1}
    silent = HTTPException(502, "x")
    silent.__cause__ = httpx.ReadTimeout("no answer")

    async def ask(answer):
        """What the field's NDVI and NDMI become, the warnings, and the silences in a row."""

        async def raster(*_args, **_kwargs):
            if isinstance(answer, BaseException):
                raise answer
            return answer

        monkeypatch.setattr(client, "raster_get_json", raster)
        caplog.clear()
        ndvi = await worker._approved_ndvi(field, nothing, unreached)
        silences = len(unreached)
        ndmi = await worker._shown_mean(field, "ndmi", unreached)
        return ndvi, ndmi, len(caplog.records), (silences, len(unreached))

    # No layer is no fault for NDMI; for NDVI only the proven absence is an answer.
    assert await ask(HTTPException(424)) == ((False, None), None, 1, (0, 0))
    assert await ask(silent) == ((False, None), None, 2, (1, 2))
    assert await ask(silent) == ((False, None), None, 2, (3, 4))
    assert await ask(HTTPException(500, "secret-body")) == ((False, None), None, 2, (0, 0))
    assert "secret-body" not in caplog.text
    none = {"field_id": "f1", "index": "ndvi", "points": [], "absence_confirmed": True}
    unreached.append("f0")
    assert await ask(none) == ((True, None), None, 0, (0, 0))
    unreached.append("f0")
    assert await ask({**none, "field_id": "f2"}) == ((False, None), None, 1, (0, 0))
    with pytest.raises(asyncio.CancelledError):
        await ask(asyncio.CancelledError())

    # A field without a boundary on record stores nothing, so nothing newer replaces its value.
    day = date.today() - timedelta(days=3)
    stored = {"last_ndvi_mean": 0.6, "last_ndvi_date": day, "revision": None}
    newer = {"mean": 0.9, "quality_gate_passed": True, "datetime": date.today().isoformat()}
    asked: list[bool] = []

    async def raster(*_args, params, **_kwargs):
        asked.append("before" in params)
        if "before" in params:
            return none | {"query_window": {"since": params["since"], "before": params["before"]}}
        return {**none, "points": [newer], "absence_confirmed": False}

    monkeypatch.setattr(client, "raster_get_json", raster)
    assert await worker._approved_ndvi(field, stored, unreached) == (True, None)
    assert asked == [False, True]

    # One silence is enough: the stored day is not asked of a raster that does not answer.
    async def away(*_args, params, **_kwargs):
        asked.append("before" in params)
        raise silent

    asked.clear()
    monkeypatch.setattr(client, "raster_get_json", away)
    assert await worker._approved_ndvi(field, stored, unreached) == (False, None)
    assert asked == [False]


async def test_only_proof_of_absence_or_approval_is_an_answer_about_ndvi(core_on_path, monkeypatch):
    from datetime import date, timedelta

    from api import raster_service_client as client

    today = date.today()
    since, asked = today - timedelta(days=14), []
    point = {"datetime": today.isoformat(), "mean": 0.5, "quality_gate_passed": True}

    async def raster(path, *, tenant_id, params, timeout_s):
        asked.append((path, tenant_id, params))
        return {"field_id": "f1", "index": "ndvi", **answer}

    async def ask(**more):
        return await client.newest_approved_ndvi("f1", tenant_id="t", since=since, **more)

    monkeypatch.setattr(client, "raster_get_json", raster)
    answer = {"points": [{**point, "geometry_revision": 3}]}
    assert await ask() == (0.5, today, 3)
    ndvi = {"index": "ndvi", "validated_ndvi": "true", "latest": 1, "grid": 32}
    assert asked.pop() == (
        "/v1/fields/f1/timeseries",
        "t",
        ndvi | {"since": since.isoformat()},
    )
    answer = {"points": [], "absence_confirmed": True}
    with pytest.raises(ValueError, match="unproven raster absence"):
        await ask(before=today)
    answer["query_window"] = {"since": since.isoformat(), "before": today.isoformat()}
    assert await ask(before=today) is None
    assert asked.pop()[2]["before"] == today.isoformat()
    tomorrow = {**point, "datetime": (today + timedelta(days=1)).isoformat()}
    answer = {"points": [tomorrow]}
    with pytest.raises(ValueError, match="another day"):
        await ask()
    for unproven in (
        {},
        {"points": []},
        {"points": [], "absence_confirmed": "true"},
        {"points": [], "absence_confirmed": True, "field_id": "f2"},
        {"points": [point], "index": "ndmi"},
        {"points": [point, point]},
        {"points": ["2026"]},
        {"points": [{**point, "quality_gate_passed": None}]},
        {"points": [{**point, "mean": float("nan")}]},
        {"points": [{**point, "mean": True}]},
        {"points": [{**point, "datetime": None}]},
        {"points": [{**point, "datetime": (since - timedelta(days=1)).isoformat()}]},
        {"points": [{**point, "datetime": (today + timedelta(days=2)).isoformat()}]},
    ):
        answer = unproven
        with pytest.raises(ValueError) as unread:
            await ask()
        assert type(unread.value) is ValueError
    answer = {"points": [], "absence_confirmed": False}  # images are there, none approved so far
    with pytest.raises(client.NoApprovedImageYet):
        await ask()
    answer = {"points": [point]}
    with pytest.raises(ValueError):
        await ask(before=today)


async def test_the_pass_stops_asking_a_service_that_does_not_answer(
    core_on_path, monkeypatch, caplog
):
    from api import imagery_automation as imagery

    worker = imagery.ImageryAutomation()
    worker._pool = object()  # reaching for the database would fail and say so
    field = imagery.TrackedField(field_id="f1", bbox=[44, 15, 45, 16], tenant_id="t")
    away = ["f"] * imagery._MAX_UNREACHED
    assert await worker._save_approved_means(field, asyncio.Semaphore(1), away, ()) is False
    assert not caplog.records
    worker._pool = None

    # The later fields of the same pass see what the earlier ones met.
    asked = []

    async def unanswered(tf, semaphore, unreached, *_rest):
        async with semaphore:
            if len(unreached) < imagery._MAX_UNREACHED:
                asked.append(tf.field_id)
                unreached.append(tf.field_id)
            return False

    async def nothing_found(**_kwargs):
        return {"items": []}

    monkeypatch.setattr(worker, "_save_approved_means", unanswered)
    monkeypatch.setattr(imagery, "search_imagery_scenes", nothing_found)
    for n in range(20):
        worker._fields[f"f{n}"] = imagery.TrackedField(field_id=f"f{n}", bbox=[n, 15, n + 1, 16])
    assert (await worker.scan_all())["values_saved"] == 0
    assert len(asked) == imagery._MAX_UNREACHED
    assert "خدمة الصور لا تجيب" in caplog.text
    # The next pass begins with others, so the same slow fields do not keep them out for ever.
    first = set(asked)
    for _ in range(20):
        asked.clear()
        await worker.scan_all()
        if set(asked) != first:
            break
    assert set(asked) != first

    async def cancelled(*_args):
        raise asyncio.CancelledError

    monkeypatch.setattr(worker, "_save_approved_means", cancelled)
    with pytest.raises(asyncio.CancelledError):
        await worker.scan_all()
