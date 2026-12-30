"""اختبار وحدة لجلب NDVI الطازج من COG في نقطة etc-dual — منطق اختيار المصدر بلا شبكة.

يقفل الصدق على سلّم الأولويّة الجديد: **تجاوز الطلب > COG طازج (real_data=true) > مخزَّن > none**.
المنطق النقيّ في ``_pick_ndvi`` يُختبَر مباشرةً؛ وسؤال raster ``_approved_ndvi`` يُختبَر
بـmock بسيط (صورة معتمَدة ⇒ متوسّطها ويومها؛ لا صورة ⇒ None؛ تعذّر القراءة ⇒ 503).
"""

from __future__ import annotations

import sys
from datetime import date
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

_PLATFORM = Path(__file__).resolve().parent.parent / "services" / "sahool-platform"
if str(_PLATFORM) not in sys.path:
    sys.path.insert(0, str(_PLATFORM))

# استيراد الراوتر يتطلّب تبعيّات المنصّة (fastapi/asyncpg…) ويُهيّئ api.main كاملاً. في وظيفة
# CI «Unit Tests» الأدنى (بلا api/requirements) تغيب هذه التبعيّات ⇒ نتخطّى الوحدة بصدق
# (تُغطّى في «Platform Unit Tests» الذي يُثبّت api/requirements) — نمط test_etc_dual_weather.
try:
    import api.main  # noqa: E402, F401 — تهيئة كاملة تسجّل الراوترات
    from api.routers import etc_dual  # noqa: E402
    from api.routers.etc_dual import EtcDualRequest, _approved_ndvi, _pick_ndvi  # noqa: E402
except Exception:  # noqa: BLE001 — تبعيّات المنصّة غير متوفّرة (بيئة Unit Tests الأدنى)
    pytest.skip("platform/api deps unavailable (minimal Unit Tests env)", allow_module_level=True)


# ─── _pick_ndvi: سلّم الأولويّة النقيّ (تجاوز > طازج > مخزَّن > none) ──────────────


def test_pick_ndvi_request_override_wins():
    """تجاوز الطلب يسبق كلّ شيء (حتّى مع طازج ومخزَّن حاضرين)."""
    used, source = _pick_ndvi(req_ndvi=0.7, fresh_ndvi=0.6, stored_ndvi=0.5)
    assert used == 0.7
    assert source == "request"


def test_pick_ndvi_fresh_beats_stored():
    """بلا تجاوز ⇒ COG الطازج يسبق المخزَّن."""
    used, source = _pick_ndvi(req_ndvi=None, fresh_ndvi=0.62, stored_ndvi=0.41)
    assert used == 0.62
    assert source == "raster_fresh_cog"


def test_pick_ndvi_stored_when_no_fresh():
    """تعذّر الطازج (None) ⇒ تدرّج للمخزَّن."""
    used, source = _pick_ndvi(req_ndvi=None, fresh_ndvi=None, stored_ndvi=0.41)
    assert used == 0.41
    assert source == "imagery_automation_fields"


def test_pick_ndvi_none_when_nothing():
    """لا تجاوز ولا طازج ولا مخزَّن ⇒ none (تدرّج صادق لا اختلاق)."""
    used, source = _pick_ndvi(req_ndvi=None, fresh_ndvi=None, stored_ndvi=None)
    assert used is None
    assert source == "none"


def test_pick_ndvi_casts_to_float():
    """قيم int/Decimal-شبيهة تُحوَّل float (المخزَّن قد يأتي Decimal من القاعدة)."""
    used, source = _pick_ndvi(req_ndvi=None, fresh_ndvi=None, stored_ndvi=1)
    assert used == 1.0
    assert isinstance(used, float)
    assert source == "imagery_automation_fields"


# ─── _approved_ndvi: لا رقم إلّا من صورةٍ يعتمدها raster اليوم ─────────────────


async def _ask(monkeypatch, answer, *, tenant="tenant-a"):
    asked = []

    async def newest(field_id, *, tenant_id, since, before=None):
        asked.append((field_id, tenant_id, since, before))
        if isinstance(answer, Exception):
            raise answer
        return await answer() if callable(answer) else answer

    monkeypatch.setattr(etc_dual, "newest_approved_ndvi", newest)
    day = date(2026, 11, 9)
    return await _approved_ndvi("field-1", tenant, day, date(2026, 11, 10)), asked


async def test_an_approved_image_gives_its_mean_and_its_own_day(monkeypatch):
    found, asked = await _ask(monkeypatch, (0.45, date(2026, 11, 9), 3))
    assert found == (0.45, date(2026, 11, 9), False)
    assert asked == [("field-1", "tenant-a", date(2026, 11, 9), date(2026, 11, 10))]


async def test_a_field_without_an_approved_image_has_no_ndvi(monkeypatch):
    assert (await _ask(monkeypatch, None))[0] == (None, None, False)
    waiting = etc_dual.NoApprovedImageYet("CANARY")
    assert (await _ask(monkeypatch, waiting))[0] == (None, None, True)


async def test_without_a_tenant_raster_is_not_asked(monkeypatch):
    """raster يحلّ الطبقات بالمستأجِر؛ fail-closed."""
    assert await _ask(monkeypatch, (0.45, date(2026, 11, 9), 3), tenant=None) == (
        (None, None, False),
        [],
    )


def _unread():
    import httpx
    from fastapi import HTTPException

    return [
        httpx.ConnectError("X-Agent-Token CANARY"),
        TimeoutError("CANARY"),
        ValueError("CANARY"),
        HTTPException(502, detail="CANARY"),
        HTTPException(503, detail={"detail": "raster_image_unreadable"}),
        # The code indicator-grid gives for an image it could not read, too.
        HTTPException(424, detail={"detail": {"code": "RASTER_INDICATOR_PRODUCT_UNAVAILABLE"}}),
        HTTPException(403),
        HTTPException(404),
    ]


@pytest.mark.parametrize("failure", _unread(), ids=lambda e: f"{type(e).__name__}-{e}"[:60])
async def test_images_that_could_not_be_read_are_not_images_that_are_not_there(
    monkeypatch, caplog, failure
):
    """قرار المالك 2026-12-29: تعطّل مخزن الصور يوقف القرار بـ503، ولا يُجاب برقمٍ قديم."""
    from fastapi import HTTPException

    with caplog.at_level("DEBUG"), pytest.raises(HTTPException) as refused:
        await _ask(monkeypatch, failure)
    assert refused.value.status_code == 503
    assert "raster_lookup_failed" in refused.value.detail
    assert "CANARY" not in refused.value.detail + caplog.text
    assert type(failure).__name__ in caplog.text


async def test_a_page_does_not_wait_for_a_silent_raster_longer_than_the_browser(monkeypatch):
    import asyncio

    from fastapi import HTTPException

    assert etc_dual._NDVI_TIMEOUT_S <= 10
    monkeypatch.setattr(etc_dual, "_NDVI_TIMEOUT_S", 0.01)
    with pytest.raises(HTTPException) as refused:
        # Without its own limit the route would hang here, and so would the suite.
        await asyncio.wait_for(_ask(monkeypatch, asyncio.Event().wait), 5)
    assert refused.value.status_code == 503


# ─── علم prefer_fresh_ndvi (افتراضه True — يسمح بتعطيل الجلب الحيّ) ──────────────


def test_prefer_fresh_ndvi_defaults_true():
    """العلم يُمكِّن الجلب الحيّ افتراضيّاً (حفظ سلوك التحسين)."""
    assert EtcDualRequest().prefer_fresh_ndvi is True


def test_prefer_fresh_ndvi_can_disable():
    """يمكن تعطيله صراحةً (الاكتفاء بالمخزَّن)."""
    assert EtcDualRequest(prefer_fresh_ndvi=False).prefer_fresh_ndvi is False


# تأكيد أنّ المساعد الخدميّ معرَّف داخل الموجِّه (البصمة محصورة في etc_dual.py)
def test_fetch_helper_lives_in_router_module():
    assert _approved_ndvi.__module__ == etc_dual.__name__
