"""Stage D — قيمة NDVI الحقيقيّة في الحالة القانونيّة (Canonical Field State).

يثبّت: (أ) recompute_field_state يُرفِق remote_sensing بصدق؛ (ب) populator أتمتة
الصور يستخرج متوسّط NDVI من نتيجة المهمّة الفرعيّة الحقيقيّة في raster
(GET /jobs/{job_id}_ndvi/result → stats.mean) ويفشل بأمان؛ (ج) v54 في MANIFEST.
يحاكي API raster الفعليّ (نتيجة المهمّة الفرعيّة + valid_pixels)، لا شكلاً مُتخيَّلاً.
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


class _NoopTx:
    async def __aenter__(self):
        return None

    async def __aexit__(self, *a):
        return False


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


class _Conn:
    """conn وهميّ: imagery (NDVI) عبر fetchrow، tenant عبر fetchval، transaction لا-عمل."""

    def __init__(self, *, ndvi_mean=None, ndvi_date=None, image_date=None):
        self._image_date = image_date
        self._ndvi = {"last_ndvi_mean": ndvi_mean, "last_ndvi_date": ndvi_date}
        self.executed = []

    def transaction(self):
        return _NoopTx()

    async def fetchrow(self, sql, *a):
        if "imagery_automation_fields" in sql:
            return self._ndvi
        if "FROM field_state" in sql:
            return None
        return None

    async def fetchval(self, sql, *a):
        if "FROM fields" in sql:
            return "t1"
        if "SELECT last_image_date" in sql:
            return self._image_date
        return None

    async def execute(self, sql, *a):
        self.executed.append((sql, a))


@pytest.mark.asyncio
async def test_remote_sensing_available_when_ndvi_present(core_on_path):
    from datetime import date

    from api.field_state_projection import recompute_field_state

    conn = _Conn(ndvi_mean=0.62, ndvi_date=date(2026, 6, 10))
    res = await recompute_field_state(conn, "fld_1")
    rs = res["state"]["remote_sensing"]
    assert rs["available"] is True
    assert rs["ndvi_mean"] == 0.62
    assert rs["ndvi_date"] == "2026-06-10"
    assert "sentinel" in rs["source"].lower()


@pytest.mark.asyncio
async def test_remote_sensing_honest_unavailable_when_absent(core_on_path):
    from api.field_state_projection import recompute_field_state

    conn = _Conn(ndvi_mean=None)  # لا قيمة محسوبة
    res = await recompute_field_state(conn, "fld_1")
    rs = res["state"]["remote_sensing"]
    assert rs == {"available": False, "ndvi_mean": None, "ndvi_date": None, "source": None}


@pytest.mark.asyncio
async def test_the_age_of_an_ndvi_is_that_of_its_own_image(core_on_path):
    """A newer image that was refused leaves the older value, which must not look fresh."""
    from datetime import date, timedelta

    from api.field_state_projection import recompute_field_state

    today = date.today()
    older = today - timedelta(days=40)
    ages = {}
    for name, conn in {
        "refused": _Conn(ndvi_mean=0.62, ndvi_date=older, image_date=today),
        "undated": _Conn(ndvi_mean=0.62, image_date=today),
        "no_value": _Conn(ndvi_date=older, image_date=today),
    }.items():
        state = (await recompute_field_state(conn, "fld_1"))["state"]
        ages[name] = state["inputs"]["ndvi_age_days"]
    # An image without an approved value is no NDVI evidence, however new it is.
    assert ages == {"refused": 40.0, "undated": None, "no_value": None}
    assert (state["validity"], state["execution_mode"]) == ("insufficient", "human_review")


def _patch_job_result(monkeypatch, result_payload):
    """P2 raster facade: ``_collect_ndvi_value`` يقرأ نتيجة المهمّة الفرعيّة عبر
    ``get_job_result`` (واجهة raster) بدل عميل httpx مُمرَّر. نُرقِّع الواجهة كما تستوردها
    الوحدة ونسجّل ``job_id`` المطلوب — النيّة محفوظة: تُقرأ المهمّة الفرعيّة «{job}_ndvi»."""
    from api import imagery_automation as ia_mod

    calls: list[str] = []

    async def _fake_get_job_result(job_id, *, tenant_id=None, timeout_s=10.0):
        calls.append(job_id)
        if job_id.endswith("_ndvi"):
            return result_payload
        return None

    monkeypatch.setattr(ia_mod, "get_job_result", _fake_get_job_result)
    return calls


@pytest.mark.asyncio
async def test_collect_ndvi_value_extracts_mean_from_subjob_result(core_on_path, monkeypatch):
    from api.imagery_automation import ImageryAutomation, TrackedField

    ia = ImageryAutomation()
    tf = TrackedField(field_id="fld_1", bbox=[44.0, 15.0, 44.1, 15.1])
    calls = _patch_job_result(
        monkeypatch,
        {
            "stats": {"mean": 0.62, "valid_pixels": 1500, "std": 0.1},
            "evidence": {"sufficient": True},
        },
    )
    await ia._collect_ndvi_value(tf, {"datetime": "2026-06-10T08:00:00Z"}, {"job_id": "jb1"})
    assert calls == ["jb1_ndvi"]
    assert tf.last_ndvi_mean == 0.62
    assert tf.last_ndvi_date == "2026-06-10"


@pytest.mark.asyncio
async def test_collect_ndvi_value_skips_when_no_valid_pixels(core_on_path, monkeypatch):
    from api.imagery_automation import ImageryAutomation, TrackedField

    ia = ImageryAutomation()
    tf = TrackedField(field_id="fld_1", bbox=[44.0, 15.0, 44.1, 15.1])
    # valid_pixels=0 ⇒ المتوسّط بلا معنى ⇒ لا حفظ (صدق)
    _patch_job_result(monkeypatch, {"stats": {"mean": 0.0, "valid_pixels": 0}})
    await ia._collect_ndvi_value(tf, {"datetime": "2026-06-10"}, {"job_id": "jb1"})
    assert tf.last_ndvi_mean is None


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "stated",
    [
        {"evidence": {"sufficient": False, "reasons": ["valid_pixel_share_below_minimum"]}},
        {"evidence": {"sufficient": "true"}},
        {"evidence": {}},
        {"evidence": "sufficient"},
        {},  # an older raster-service does not say
    ],
)
async def test_an_image_that_is_not_approved_gives_no_value(core_on_path, monkeypatch, stated):
    """One tenth of the field valid was enough for the mean to become the field's NDVI."""
    from api import imagery_automation as mod

    async def result(job_id, *, tenant_id=None):
        return {"stats": {"mean": 0.55, "valid_pixels": 10, "nodata_pixels": 90}, **stated}

    monkeypatch.setattr(mod, "get_job_result", result)
    ia = mod.ImageryAutomation()
    tf = mod.TrackedField(field_id="fld_1", bbox=[44.0, 15.0, 44.1, 15.1])
    tf.last_ndvi_mean, tf.last_ndvi_date = 0.7, "2026-06-01"
    image, body = {"datetime": "2026-06-10"}, {"job_id": "jb1"}
    # Final, not to be asked again: the image will not become better.
    assert await ia._collect_ndvi_value(tf, image, body) is True
    assert await ia._collect_spectral_values(tf, image, body) is True
    assert (tf.last_ndvi_mean, tf.last_ndvi_date) == (0.7, "2026-06-01")
    assert (tf.last_ndmi_mean, tf.last_msi_mean) == (None, None)


@pytest.mark.asyncio
async def test_collect_ndvi_value_fails_safe_without_job(core_on_path, monkeypatch):
    from api.imagery_automation import ImageryAutomation, TrackedField

    ia = ImageryAutomation()
    tf = TrackedField(field_id="fld_1", bbox=[44.0, 15.0, 44.1, 15.1])
    calls = _patch_job_result(monkeypatch, {})
    # لا job_id ولا last_indicator_job ⇒ تخطٍّ صامت، لا نداء
    await ia._collect_ndvi_value(tf, {"datetime": "2026-06-10"}, {})
    assert tf.last_ndvi_mean is None
    assert calls == []


def test_v54_migration_in_manifest_before_append_only():
    manifest = os.path.join(ROOT, "migrations", "MANIFEST.txt")
    with open(manifest, encoding="utf-8") as f:
        lines = [ln.strip() for ln in f if ln.strip() and not ln.strip().startswith("#")]
    assert "v54_imagery_ndvi_value.sql" in lines
    assert lines.index("v54_imagery_ndvi_value.sql") < lines.index("v9_append_only_enforcement.sql")
    assert os.path.exists(os.path.join(ROOT, "migrations", "v54_imagery_ndvi_value.sql"))


@pytest.mark.asyncio
@pytest.mark.parametrize("value", [True, False, float("nan"), float("inf"), -1.01, 1.01])
async def test_invalid_stored_ndvi_cannot_supply_a_current_observation(core_on_path, value):
    from datetime import date

    from api.field_state_projection import recompute_field_state

    conn = _Conn(ndvi_mean=value, ndvi_date=date.today(), image_date=date.today())
    state = (await recompute_field_state(conn, "fld_1"))["state"]
    assert state["inputs"]["ndvi_age_days"] is None
    assert (state.get("remote_sensing") or {}).get("ndvi_mean") is None


@pytest.mark.asyncio
async def test_reconciling_a_legacy_geometry_clears_unbound_ndvi_only_after_cas(core_on_path):
    from unittest.mock import AsyncMock, MagicMock

    from api import imagery_automation as ia

    automation = ia.ImageryAutomation()
    pool = MagicMock()
    conn = _Conn()
    pool.acquire.return_value.__aenter__.return_value = conn
    automation.set_pool(pool)
    field = ia.TrackedField(
        "fld_1",
        [44, 15, 44.1, 15.1],
        geometry_version=1,
        tracking_revision=0,
        needs_reconciliation=True,
    )
    conn.fetchval = AsyncMock(side_effect=[None, 1, 2])
    writer = AsyncMock()
    automation._execute_as_imagery_caller = writer
    with pytest.raises(ia.ImageryTrackingConflict):
        await automation._persist_field(field)
    writer.assert_not_awaited()
    assert await automation._persist_field(field)
    assert await automation._persist_field(field)
    writer.assert_awaited_once_with(conn, ia._WRITE_VEGETATION, field.field_id, None, None)


@pytest.mark.asyncio
@pytest.mark.parametrize("age", [14, 15, None, -2, -1])
async def test_only_current_ndvi_feeds_agronomic_truths(core_on_path, age):
    from datetime import date, timedelta

    from api.field_state_projection import recompute_field_state

    today = date.today()
    observed = None if age is None else today - timedelta(days=age)
    conn = _Conn(ndvi_mean=0.62, ndvi_date=observed, image_date=today)
    state = (await recompute_field_state(conn, "fld_1"))["state"]
    # The stored measurement stays visible with its own date.
    assert state["remote_sensing"]["ndvi_mean"] == 0.62
    # It speaks for the crop of today under the same rule as ETc. Only alerts allow clock skew.
    truths = state["agronomic"]["operational_truths"]
    assert ("crop_vigor" in truths) is (age == 14)
    assert ("lai" in truths) is (age == 14)
