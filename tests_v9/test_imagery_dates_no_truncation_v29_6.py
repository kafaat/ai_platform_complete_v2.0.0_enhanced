"""حارس انحدار: سلسلة تواريخ الصور لا تُبتَر عند سنتين+ وتُبقي الأحدث.

الخلل (قبل v29.6): ``list_asset_dates`` كان يستخدم ``LIMIT 100`` مع ``ORDER BY
acquisition_date ASC`` — فسلسلة Sentinel-2 لسنتين (≈146 مروراً، وغالباً >100 بعد
رفض الغيوم) تُبتَر، والأسوأ أنّها تُبقي **أقدم** 100 وتُسقط الأحدث. النتيجة: شريط
الصور الزمنيّ (DateScrubber) يعرض 2024 ويفقد 2026.

الإصلاح: السقف الافتراضيّ 800 (يسع 5 سنوات لعدّة مؤشّرات)، والاستعلام يأخذ الأحدث
(DESC+LIMIT) ثمّ يُرجِعها تصاعديّاً. هذا الاختبار يحاكي دلالة الاستعلام على >100
تاريخ ويؤكّد: (أ) لا بتر دون السقف، (ب) عند البتر تبقى الأحدث لا الأقدم، (ج) الترتيب
النهائيّ تصاعديّ.
"""

from __future__ import annotations

import datetime as _dt
import importlib.util
import sys
import types
from pathlib import Path

import pytest

REPO = Path(__file__).resolve().parents[1]
DB_PERSIST = REPO / "services" / "raster-service" / "db_persist.py"


@pytest.fixture(autouse=True)
def _raster_modules_are_importable(monkeypatch):
    # The loaded file imports its siblings; no other test file has to add this path first.
    monkeypatch.syspath_prepend(str(DB_PERSIST.parent))


def _load_db_persist():
    """حمّل db_persist مع كبت تبعيّاته الخارجيّة (asyncpg) إن غابت."""
    if "asyncpg" not in sys.modules:
        stub = types.ModuleType("asyncpg")
        sys.modules["asyncpg"] = stub
    spec = importlib.util.spec_from_file_location("raster_db_persist", DB_PERSIST)
    mod = importlib.util.module_from_spec(spec)
    assert spec.loader is not None
    spec.loader.exec_module(mod)
    return mod


class _FakeConn:
    """اتّصال asyncpg مُزيّف يحاكي دلالة SQL (DESC+LIMIT داخليّ ثمّ ASC خارجيّ)."""

    def __init__(self, all_dates: list[str]) -> None:
        self._all = all_dates

    async def execute(self, *_a, **_k):  # set_config
        return "SET"

    async def fetch(self, _sql, field_id, index_name, tenant_id, limit, since, before):
        # حاكِ الاستعلام: distinct + DESC + LIMIT ثمّ ORDER BY ASC خارجيّ.
        distinct = sorted(set(self._all), reverse=True)  # DESC
        newest = distinct[: int(limit)]  # LIMIT (الأحدث)
        ascending = sorted(newest)  # ORDER BY ad ASC خارجيّ
        return [{"acq": d} for d in ascending]

    async def close(self):
        return None


def _two_years_of_dates(n: int) -> list[str]:
    """n تاريخ اكتساب كلّ 5 أيّام تنازليّاً من اليوم (يحاكي إعادة زيارة Sentinel-2)."""
    base = _dt.date(2026, 6, 1)
    return [(base - _dt.timedelta(days=5 * i)).isoformat() for i in range(n)]


@pytest.mark.unit
def test_default_limit_covers_two_years() -> None:
    """السقف الافتراضيّ يتّسع لسلسلة سنتين (>140 تاريخاً) بلا بتر."""
    import asyncio

    mod = _load_db_persist()
    dates = _two_years_of_dates(150)  # > سقف 100 القديم

    async def _connect(ds=dates):
        return _FakeConn(ds)

    mod._connect = _connect  # type: ignore[assignment]
    out = asyncio.run(mod.list_asset_dates("f1", "ndvi", tenant_id="t1"))
    assert len(out) == 150, f"سلسلة سنتين بُترت: أُرجِع {len(out)} من 150"
    assert out == sorted(out), "الترتيب النهائيّ يجب أن يكون تصاعديّاً"


@pytest.mark.unit
def test_when_capped_keeps_newest_not_oldest() -> None:
    """عند تجاوز السقف، تبقى الأحدث لا الأقدم (إصلاح ASC→DESC)."""
    import asyncio

    mod = _load_db_persist()
    dates = _two_years_of_dates(1000)  # يتجاوز السقف الافتراضيّ 800

    async def _connect(ds=dates):
        return _FakeConn(ds)

    mod._connect = _connect  # type: ignore[assignment]

    out = asyncio.run(mod.list_asset_dates("f1", "ndvi", tenant_id="t1"))
    assert len(out) == 800, f"توقّع 800 (السقف)، حصل {len(out)}"
    newest_expected = max(dates)
    oldest_all = min(dates)
    assert out[-1] == newest_expected, "يجب الاحتفاظ بأحدث تاريخ"
    assert oldest_all not in out, "أقدم تاريخ يجب أن يُسقَط عند البتر (لا العكس)"


@pytest.mark.unit
def test_signature_default_raised_above_100() -> None:
    """توقيع الدالة: السقف الافتراضيّ رُفِع فوق 100 (حارس ضدّ العودة للخلل)."""
    import inspect

    mod = _load_db_persist()
    sig = inspect.signature(mod.list_asset_dates)
    default = sig.parameters["limit"].default
    assert default >= 600, f"السقف الافتراضيّ {default} < 600 — سيبتر سلسلة سنتين+"


@pytest.mark.unit
def test_caller_does_not_reimpose_cap() -> None:
    """المُستدعي في field_timeseries لا يُعيد فرض limit=100 (حارس مصدريّ).

    الإصلاح يعتمد على أنّ المُستدعي يترك السقف الافتراضيّ (800)؛ إعادة تمرير
    limit=100 صراحةً كانت الخلل الأصليّ. هذا يمنع عودته بصمت.
    """
    fields_router = (REPO / "services" / "raster-service" / "routers" / "fields.py").read_text(
        encoding="utf-8"
    )
    # نطاق استدعاء list_asset_dates يجب ألّا يحوي limit=100 مُعاداً.
    idx = fields_router.find("list_asset_dates")
    assert idx != -1, "استدعاء list_asset_dates اختفى — تحقّق من مسار الترطيب"
    window = fields_router[idx : idx + 220]
    assert "limit=100" not in window, (
        "field_timeseries يُعيد فرض limit=100 — يبتر سلسلة سنتين+ من جديد"
    )


@pytest.mark.unit
def test_query_orders_newest_first_before_limit() -> None:
    """الاستعلام يأخذ الأحدث (DESC داخليّ) لا الأقدم — حارس مصدريّ ضدّ ASC+LIMIT."""
    src = DB_PERSIST.read_text(encoding="utf-8")
    idx = src.find("def list_asset_dates")
    # نقصّ حتّى الدالّة التالية (نافذة ثابتة تنكسر عند إضافة تعليقات للاستعلام).
    nxt = src.find("\nasync def ", idx + 1)
    body = src[idx : nxt if nxt != -1 else idx + 2000]
    assert "ORDER BY ad DESC" in body, "يجب ترتيب DESC داخليّ لالتقاط الأحدث قبل LIMIT"
    assert "ORDER BY ad ASC" in body, "يجب إعادة الترتيب تصاعديّاً للمُستدعي"
