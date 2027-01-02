"""إسقاط الحالة القانونيّة المُخزَّن (Canonical Field State — Phase 2).

يثبّت منطق recompute_field_state (كشف التبدّل + UPSERT) عبر conn وهميّ بلا قاعدة
بيانات، ووجود حدث FIELD_STATE_CHANGED + هجرة v53 في MANIFEST. التطبيق الفعليّ
للهجرة على Postgres يغطّيه Integration Tests (يطبّق كلّ migrations).
"""

from __future__ import annotations

import os
import sys

import pytest

pytestmark = pytest.mark.unit  # CI يشغّل -m unit؛ بلا الوسم لا يُنفَّذ

ROOT = os.path.join(os.path.dirname(__file__), "..")
CORE = os.path.join(ROOT, "services/sahool-platform")


@pytest.fixture(scope="module")
def core_on_path():
    if CORE not in sys.path:
        sys.path.insert(0, CORE)
    pytest.importorskip("fastapi")


@pytest.fixture(autouse=True)
def _no_ec_candidates(monkeypatch):
    """W1-03: field_state reads the ECe per analyte (lab_store.soil_analyte_candidates); this
    stand-in has no lab rows, so that reader is stubbed at function level: no EC evidence."""
    if CORE not in sys.path:
        sys.path.insert(0, CORE)
    import api.lab_store as store

    async def candidates(conn, *, field_id, analyte, tenant_id=None, limit=20):
        return []

    monkeypatch.setattr(store, "soil_analyte_candidates", candidates)


class _FakeConn:
    """conn وهميّ: يجيب fetchval/fetchrow حسب نصّ الاستعلام، ويسجّل execute."""

    def __init__(
        self,
        *,
        last_image_date=None,
        soil=None,
        weather=None,
        weather_quality=None,
        tenant_id="t1",
        prev=None,
    ):
        self.last_image_date = last_image_date
        self.soil = soil
        self.weather = weather
        self.weather_quality = weather_quality
        self.tenant_id = tenant_id
        self.prev = prev
        self.executed: list = []

    def transaction(self):
        # SAVEPOINT وهميّ (gather يلفّ قراءة NDVI بمعاملة فرعيّة) — لا-عمل.
        class _Tx:
            async def __aenter__(self_):
                return None

            async def __aexit__(self_, *a):
                return False

        return _Tx()

    async def fetchval(self, sql, *args):
        if "imagery_automation_fields" in sql:
            return self.last_image_date
        if "soil_lab_tests" in sql:
            return self.soil
        if "FROM fields" in sql:
            return self.tenant_id
        return None

    async def fetchrow(self, sql, *args):
        if "FROM field_state" in sql:
            return self.prev
        if "weather_automation_cache" in sql and self.weather is not None:
            return {
                "quality": self.weather_quality,
                "fetch_age": self.weather,
                "observation_age": self.weather,
            }
        if "last_ndvi_mean" in sql and self.last_image_date:
            return {"last_ndvi_mean": 0.5, "last_ndvi_date": self.last_image_date}
        return None

    async def execute(self, sql, *args):
        self.executed.append((sql, args))


@pytest.mark.asyncio
async def test_recompute_upserts_and_flags_changed_when_no_prev(core_on_path):
    from api.field_state_projection import recompute_field_state

    conn = _FakeConn(prev=None)  # لا صفّ سابق ⇒ changed
    res = await recompute_field_state(conn, "fld_1")
    assert res["changed"] is True
    assert res["state"]["validity"] == "insufficient"  # لا مصادر ⇒ بيانات ناقصة
    assert len(conn.executed) == 1  # UPSERT واحد
    # الوسيط الأوّل في UPSERT هو field_id، و13 وسيطاً ($1..$13؛ computed_at=NOW())
    assert conn.executed[0][1][0] == "fld_1"
    assert len(conn.executed[0][1]) == 13


@pytest.mark.asyncio
async def test_read_only_recompute_returns_projection_without_upsert(core_on_path):
    from api.field_state_projection import recompute_field_state

    conn = _FakeConn(prev={"validity": "valid", "execution_mode": "auto"})
    res = await recompute_field_state(conn, "fld_1", persist=False)
    assert res["state"]["validity"] == "insufficient"
    assert res["changed"] is False
    assert not conn.executed


@pytest.mark.asyncio
async def test_recompute_no_change_when_same_validity(core_on_path):
    from api.field_state_projection import recompute_field_state

    # حالة سابقة بنفس النتيجة (insufficient/human_review) ⇒ لا تبدّل
    conn = _FakeConn(prev={"validity": "insufficient", "execution_mode": "human_review"})
    res = await recompute_field_state(conn, "fld_1")
    assert res["changed"] is False
    assert len(conn.executed) == 1  # يُحفظ مع ذلك (تحديث computed_at)


@pytest.mark.asyncio
async def test_recompute_changed_when_validity_differs(core_on_path):
    from api.field_state_projection import recompute_field_state

    conn = _FakeConn(prev={"validity": "valid", "execution_mode": "auto"})
    res = await recompute_field_state(conn, "fld_1")
    assert res["changed"] is True  # valid → insufficient


@pytest.mark.asyncio
async def test_recompute_skips_upsert_for_unknown_field(core_on_path):
    from api.field_state_projection import recompute_field_state

    conn = _FakeConn(tenant_id=None)  # حقل غير موجود ضمن المستأجِر
    res = await recompute_field_state(conn, "ghost")
    assert res["changed"] is False
    assert conn.executed == []  # لا حفظ إسقاط يتيم


@pytest.mark.asyncio
@pytest.mark.parametrize("quality", ["degraded", "insufficient"])
async def test_declared_not_validated_weather_escalates_auto_to_human_review(core_on_path, quality):
    """R-DX02: the cache used to drop the owner's ``quality_status``; a degraded reading
    then fed a ``valid``/``auto`` state. The declaration now reaches the projection."""
    from datetime import date

    from api.field_state_projection import recompute_field_state

    conn = _FakeConn(last_image_date=date.today(), weather=1.0, weather_quality=quality)
    state = (await recompute_field_state(conn, "fld_1"))["state"]
    assert state["execution_mode"] == "human_review"
    assert state["validity"] == "degraded"
    assert any(quality in r for r in state["reasons_ar"])


@pytest.mark.asyncio
@pytest.mark.parametrize("quality", ["validated", None])
async def test_validated_or_undeclared_weather_keeps_auto(core_on_path, quality):
    """Positive control: the same fresh inputs stay valid/auto (undeclared = legacy rows)."""
    from datetime import date

    from api.field_state_projection import recompute_field_state

    conn = _FakeConn(last_image_date=date.today(), weather=1.0, weather_quality=quality)
    state = (await recompute_field_state(conn, "fld_1"))["state"]
    assert (state["validity"], state["execution_mode"]) == ("valid", "auto")


def test_field_state_changed_event_registered(core_on_path):
    from api.event_bus import EventType

    assert EventType["FIELD_STATE_CHANGED"].value == "field.state_changed"


def test_rls_tables_after_force_all_are_explicitly_forced():
    """كلّ جدول يُفعّل RLS ويُنشأ بعد v9_rls_force_all يجب أن يَفرض RLS صراحةً.

    v9_rls_force_all يفرض RLS على الجداول الموجودة وقت تشغيله فقط؛ الجداول المُنشأة
    بعده (في إقلاع نظيف) لا يلتقطها ⇒ يتجاوز مالكُ الجدول العزلَ. هذا الحارس يمنع
    تكرار الثغرة (ملاحظة مراجعة Copilot — PR #131).
    """
    mdir = os.path.join(ROOT, "migrations")
    with open(os.path.join(mdir, "MANIFEST.txt"), encoding="utf-8") as f:
        order = [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]
    force_all_idx = order.index("v9_rls_force_all.sql")
    offenders = []
    for fname in order[force_all_idx + 1 :]:
        path = os.path.join(mdir, fname)
        if not os.path.exists(path):
            continue
        sql = open(path, encoding="utf-8").read()
        if "ENABLE ROW LEVEL SECURITY" in sql and "FORCE ROW LEVEL SECURITY" not in sql:
            offenders.append(fname)
    assert offenders == [], f"جداول تُفعّل RLS بلا FORCE بعد v9_rls_force_all: {offenders}"


def test_v53_migration_in_manifest_and_exists():
    manifest = os.path.join(ROOT, "migrations", "MANIFEST.txt")
    with open(manifest, encoding="utf-8") as f:
        lines = [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]
    assert "v53_field_state_projection.sql" in lines
    # يُطبَّق قبل فرض append-only (وإلّا لا توجد الجداول وقت الحظر)
    assert lines.index("v53_field_state_projection.sql") < lines.index(
        "v9_append_only_enforcement.sql"
    )
    assert os.path.exists(os.path.join(ROOT, "migrations", "v53_field_state_projection.sql"))


@pytest.mark.asyncio
@pytest.mark.parametrize(("ndvi_days", "from_ndvi"), [(0, True), (14, True), (15, False)])
async def test_recompute_uses_dual_forecast_when_enabled(
    core_on_path, monkeypatch, ndvi_days, from_ndvi
):
    from datetime import date, timedelta

    from api import field_state_projection as projection
    from api import weather_service_client

    class ForecastConn(_FakeConn):
        async def fetchrow(self, sql, *args):
            if "SELECT last_ndvi_mean" in sql:
                taken = date.today() - timedelta(days=ndvi_days)
                return {"last_ndvi_mean": 0.6, "last_ndvi_date": taken}
            if "SELECT crop, planting_date" in sql:
                return {
                    "crop": "قمح",
                    "planting_date": date.today() - timedelta(days=60),
                    "lat": 15.5,
                    "lon": 44.0,
                    "elevation_m": 1200,
                }
            if "SELECT c.data_json FROM weather_automation_cache" in sql:
                pytest.fail(
                    "A complete forecast should supply ET0 without reading the legacy cache"
                )
            return await super().fetchrow(sql, *args)

    async def forecast(lat, lon, *, days):
        return {
            "days": [
                {
                    "date": date.today().isoformat(),
                    "temp_max_c": 34.0,
                    "temp_min_c": 18.0,
                    "rh_mean_pct": 30.0,
                    "wind_mean_10m_ms": 4.0,
                    "solar_radiation_mj_m2": 25.0,
                }
            ]
        }

    async def et0(**kwargs):
        assert kwargs["wind_2m_ms"] == pytest.approx(2.992, abs=0.002)
        return {"et0_mm": 7.5, "method": "fao56_penman_monteith", "quality_status": "validated"}

    monkeypatch.setenv("FEATURE_CANONICAL_ETC_DUAL", "1")
    monkeypatch.setattr(weather_service_client, "get_weather_forecast", forecast)
    monkeypatch.setattr(weather_service_client, "get_et0_product", et0)
    conn = ForecastConn()
    result = await projection.recompute_field_state(conn, "fld_1")
    water = result["state"]["water"]
    assert water["etc_source"] == "dual_kc"
    assert water["et0_mm"] == 7.5
    assert water["etc_mm"] == water["etc_dual_mm"]
    assert any("NDVI" in text for text in water["dual_assumptions"]) is from_ndvi


@pytest.mark.asyncio
async def test_fetch_age_alone_cannot_authorize_automatic_execution(core_on_path, monkeypatch):
    from datetime import date

    from api import field_state_projection as projection

    conn = _FakeConn(last_image_date=date.today(), weather=1.0, weather_quality="validated")
    fresh = await projection.gather_field_freshness(conn, "fld_1")
    fresh.update(
        weather_age_basis="fetch_only",
        weather_observation_age_hours=None,
        weather_fetch_age_hours=1.0,
    )

    async def cached(*args):
        return fresh

    monkeypatch.setattr(projection, "gather_field_freshness", cached)
    state = (await projection.recompute_field_state(conn, "fld_1"))["state"]
    assert state["execution_mode"] == "human_review"
    assert state["validity"] == "degraded"
    assert state["inputs"]["weather_age_hours"] == 1.0
    assert state["inputs"]["weather_age_basis"] == "fetch_only"
    assert state["inputs"]["weather_observation_age_hours"] is None
    assert any("وقت الرصد" in reason for reason in state["reasons_ar"])
