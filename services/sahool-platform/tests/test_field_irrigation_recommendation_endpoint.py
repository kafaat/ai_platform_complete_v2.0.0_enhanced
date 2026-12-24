"""اختبار نقطة توصية الريّ المُثراة من حالة الحقل (WS-D.2) — الوصل + fail-closed.

يتحقّق أنّ النقطة تقرأ الاستنزاف/TAW آليّاً وتمرّرهما لبوّابة الاتّساق ثمّ للمنتِج:
  • حالة متّسقة طازجة ⇒ recommendation_ready + should_irrigate + ownership candidate.
  • Dr مفقود ⇒ insufficient_data، recommendation=None (مفقود ≠ صفر).
  • Dr > TAW ⇒ inconsistent_state، recommendation=None (لا قصّ صامت).
لا قاعدة بيانات: نُحقن اتّصالاً وهميّاً + سياق حقل عبر monkeypatch.
"""

from __future__ import annotations

import contextlib
from datetime import UTC, date, datetime

import api.routers.irrigation_recommendation as mod
import pytest
from api.routers.irrigation_recommendation import (
    FieldIrrigationRequest,
    field_irrigation_recommendation,
)


class _Tx:
    async def __aenter__(self):
        return self

    async def __aexit__(self, *a):
        return False


class _FakeConn:
    def __init__(
        self,
        *,
        depletion_mm,
        age_hours=5.0,
        confidence=0.9,
        soil_texture=None,
        spectral=None,
        decision=None,
        history=None,
    ):
        self._decision = decision  # عمود ``water_ledger.decision`` كما يكتبه العامل
        # القيودُ الأقدم (الأحدثُ أوّلاً) بعد قيد اليوم. الافتراضيّ: تهيئةٌ بريٍّ مقيس — سلسلةٌ
        # مرساتُها معلومة، فلا يتغيّر ما تقيسه الاختباراتُ التي لا تعني السلسلة.
        self._history = (
            history
            if history is not None
            else [{"depletion_mm": 20.0, "decision": "auto:bootstrap_assumed_field_capacity"}]
        )
        self._depletion = depletion_mm
        self._age = age_hours
        self._conf = confidence
        self._soil_texture = soil_texture
        self._spectral = spectral  # dict: ndmi/msi/ndmi_date/msi_date

    def transaction(self):
        return _Tx()

    async def fetch(self, sql, *a):
        if "FROM soil_lab_tests" in sql:
            row = await self.fetchrow(sql, *a)
            return [row] if row else []
        if "FROM water_ledger" in sql and self._depletion is not None:
            head = {"depletion_mm": self._depletion, "decision": self._decision}
            return [head, *self._history]
        return []

    async def fetchval(self, sql, *a):
        """A field with an efficiency on record and no assigned water source."""
        if "clock_timestamp" in sql:
            return datetime.now(UTC)
        return 80.0 if "irrigation_efficiency_pct" in sql else None

    async def fetchrow(self, sql, *a):
        if "FROM seasons" in sql:
            return {"season_id": "season_2026"}
        if "FROM water_ledger" in sql:
            if self._depletion is None:
                return None
            return {
                "depletion_mm": self._depletion,
                "confidence": self._conf,
                "soil_moisture_pct": None,
                "ledger_date": date(2026, 7, 9),
                "age_hours": self._age,
                "decision": self._decision,
            }
        if "FROM soil_lab_tests" in sql:
            if self._soil_texture is None:
                return None
            return {
                "sampled_on": date(2026, 5, 1),
                "result": {"texture": self._soil_texture},
                "age_days": 40.0,
                "evidence_ref": "soil_lab_results:test-result",
            }
        if "FROM imagery_automation_fields" in sql:
            if self._spectral is None:
                return None
            return {
                "last_ndmi_mean": self._spectral.get("ndmi"),
                "last_msi_mean": self._spectral.get("msi"),
                "last_ndmi_date": self._spectral.get("ndmi_date"),
                "last_msi_date": self._spectral.get("msi_date"),
            }
        return None


def _fake_et0_product(**over):
    base = {
        "product": "et0",
        "et0_mm": 5.1,
        "method": "hargreaves_fallback",
        "quality_status": "degraded",
        "formula_version": "et0/fao56-pm/1.0.0",
        "unit": "mm/day",
        "valid_time": None,
        "weather_snapshot_id": "wsnap/sha1/1:deadbeefcafef00d",
        "input_completeness": 0.33,
        "missing_inputs": ["rh_mean_pct", "solar_rad_mj_m2"],
        "invalid_inputs": [],
        "limitations": ["Hargreaves fallback; not locally calibrated"],
    }
    base.update(over)
    return base


def _pm_et0_product():
    return _fake_et0_product(
        method="fao56_penman_monteith",
        quality_status="validated",
        input_completeness=1.0,
        missing_inputs=[],
        limitations=[],
    )


def _patch(monkeypatch, conn, *, engine=None, engine_raises=None, stage="mid"):
    @contextlib.asynccontextmanager
    async def _tc(_user):
        yield conn

    async def _ctx(_conn, _field_id):
        return (16.0, 44.9, "wheat", stage, 40 if stage is not None else None)

    async def _engine(**_kw):
        if engine_raises is not None:
            raise engine_raises
        return engine if engine is not None else _fake_et0_product()

    from api import raster_service_client

    async def _no_grid(field_id, *, tenant_id, index, date, timeout_s):
        return None

    monkeypatch.setattr(raster_service_client, "get_indicator_grid", _no_grid)

    # Keep the shared route fixture offline. No drainage assessment is available.
    async def _no_drainage_assessment(tenant_id, field_id):
        return None

    monkeypatch.setattr(mod, "get_field_waterlogging", _no_drainage_assessment)
    monkeypatch.setattr(mod, "tenant_connection", _tc)
    monkeypatch.setattr(mod, "_field_weather_context", _ctx)
    # كلّ ET0 من المحرّك — نُثبِّت نقطة الوصل (لا شبكة) لنُثبِت أنّ المسار يستهلكها.
    monkeypatch.setattr(mod, "_engine_et0", _engine)


_REQ = FieldIrrigationRequest(
    t_min_c=18.0, t_max_c=34.0, policy="water_saving", rain_recent_mm=0.0, forecast_rain_mm=3.0
)


class _SeasonConn(_FakeConn):
    """The active season names its irrigation method (seasons.irrigation_type)."""

    def __init__(self, method, **kw):
        super().__init__(depletion_mm=60.0, **kw)
        self._method = method

    async def fetchrow(self, sql, *a):
        if "FROM seasons" in sql:
            return {"season_id": "season_2026", "irrigation_type": self._method}
        return await super().fetchrow(sql, *a)


@pytest.mark.asyncio
async def test_rainfed_field_reports_water_need_without_a_refill_schedule(monkeypatch):
    answers = {}
    for method in ("rainfed", "pivot"):
        _patch(monkeypatch, _SeasonConn(method), engine=_pm_et0_product())
        answers[method] = (await field_irrigation_recommendation("fld_1", _REQ, user=object()))[
            "recommendation"
        ]
    assert answers["pivot"]["should_irrigate"] is True
    assert answers["rainfed"]["should_irrigate"] is None
    assert answers["rainfed"]["target_refill_mm"] is None
    assert answers["rainfed"]["trigger_reason"] == "rainfed_water_assessment"
    assert answers["rainfed"]["net_irrigation_mm"] == answers["pivot"]["net_irrigation_mm"]


class _FieldMethodConn(_SeasonConn):
    """No active-season method; the field row carries the registered one."""

    def __init__(self, season_method, field_method):
        super().__init__(season_method)
        self._field_method = field_method

    async def fetchrow(self, sql, *a):
        if "FROM fields" in sql:
            return {"irrigation_type": self._field_method}
        return await super().fetchrow(sql, *a)


@pytest.mark.asyncio
@pytest.mark.parametrize(
    "season_method, field_method, expected",
    [
        (" Rainfed ", None, "rainfed"),
        ("rain-fed", None, "rainfed"),
        (None, "Dryland", "rainfed"),
        ("بعلي", None, "rainfed"),
        ("RAINFED", "pivot", "rainfed"),
        (None, "rainfed", "rainfed"),
        ("", " rainfed", "rainfed"),
        (None, None, None),
        ("pivot", "rainfed", "pivot"),
    ],
)
async def test_rainfed_detection_normalises_and_falls_back_to_the_field(
    monkeypatch, season_method, field_method, expected
):
    _patch(monkeypatch, _FieldMethodConn(season_method, field_method), engine=_pm_et0_product())
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["irrigation_type"] == expected
    rainfed = out["recommendation"]["trigger_reason"] == "rainfed_water_assessment"
    assert rainfed is (expected == "rainfed")


@pytest.mark.asyncio
async def test_rainfed_field_never_submits_or_specifies_manual_execution(monkeypatch):
    async def forbidden(*_a, **_kw):
        raise AssertionError("a rainfed field must not submit an irrigation candidate")

    _patch(monkeypatch, _SeasonConn("rainfed"), engine=_pm_et0_product())
    monkeypatch.setattr(mod, "_submit_candidate_to_decision", forbidden)
    out = await field_irrigation_recommendation(
        "fld_1", _REQ.model_copy(update={"submit_to_decision": True}), user=object()
    )
    assert out["approval_state"] == "blocked_rainfed_capability_unverified"
    assert out.get("decision_id") is None

    monkeypatch.setattr(mod, "has_permission", lambda *_a: True)
    with pytest.raises(mod.HTTPException) as e:
        await field_irrigation_recommendation(
            "fld_1",
            # Any manual intent: the rainfed refusal comes before the intent is read.
            FieldIrrigationRequest().model_copy(update={"manual_execution": object()}),
            user=object(),
        )
    assert e.value.status_code == 409
    assert e.value.detail == "rainfed_supplemental_capability_unverified"


@pytest.mark.asyncio
async def test_ready_produces_candidate(monkeypatch):
    # Dr=60, TAW من الافتراضيّ (~؟) — نتحقّق من البنية لا القيمة الدقيقة.
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0))
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["status"] == "recommendation_ready"
    assert out["field_id"] == "fld_1"
    assert out["season_id"] == "season_2026"
    assert out["ownership"] == "recommendation_candidate → decision-service"
    assert "should_irrigate" in out["recommendation"]
    assert out["calibrated"] is False
    assert any(e.startswith("water-ledger:") for e in out["evidence_ids"])


@pytest.mark.asyncio
async def test_missing_growth_stage_does_not_use_mid_stage_kc(monkeypatch):
    _patch(
        monkeypatch,
        _FakeConn(depletion_mm=60.0),
        stage=None,
        engine_raises=AssertionError("Unknown stage must block before weather evaluation"),
    )
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["status"] == "insufficient_data"
    assert out["recommendation"] is None
    assert out["inputs"]["stage"] is None
    assert "growth_stage_unavailable" in out["limitations"]


@pytest.mark.asyncio
async def test_et0_provenance_from_weather_engine(monkeypatch):
    # نَسَب ET0 يأتي من المحرّك: method/quality/formula_version/snapshot + مصدر صريح.
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0))
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    et0 = out["et0"]
    assert et0["source"] == "weather-engine"
    assert et0["method"] == "hargreaves_fallback"
    assert et0["formula_version"] == "et0/fao56-pm/1.0.0"
    assert et0["weather_snapshot_id"] == "wsnap/sha1/1:deadbeefcafef00d"
    assert et0["quality_status"] == "degraded"
    assert et0["missing_inputs"] == ["rh_mean_pct", "solar_rad_mj_m2"]
    assert et0["invalid_inputs"] == []
    assert et0["limitations"] == ["Hargreaves fallback; not locally calibrated"]
    # نَسَب المحرّك في أدلّة القرار.
    assert any(e.startswith("weather-engine-et0:") for e in out["evidence_ids"])
    # WS-C.1b Zero-Legacy: لا مقارنة ظلّيّة إرثيّة بعد الآن (المحرّك مصدر ET0 الوحيد).
    assert "shadow" not in et0


@pytest.mark.asyncio
async def test_msi_reaches_irrigation_candidate(monkeypatch):
    # WS-D.3: NDMI+MSI بتاريخين متوافقين ⇒ التأكيد الطيفيّ يصل المرشَّح (لم يعد ميتاً).
    _patch(
        monkeypatch,
        _FakeConn(
            depletion_mm=60.0,
            spectral={
                "ndmi": 0.05,
                "msi": 1.6,
                "ndmi_date": date.today(),
                "msi_date": date.today(),
            },
        ),
    )
    from types import SimpleNamespace

    from core.crop_intelligence.spectral import build_canonical_spectral_state

    async def server_product(**kwargs):
        return build_canonical_spectral_state(
            ndvi=0.4,
            ndmi=0.05,
            msi=1.4,
            quality_status="validated",
            source_authority="raster-service",
            index_provenance={
                name: {
                    "value": value,
                    "quality_status": "validated",
                    "acquisition_date": date.today().isoformat(),
                    "product_id": "qa:" + name,
                }
                for name, value in (("ndmi", 0.05), ("msi", 1.4))
            },
        )

    monkeypatch.setattr(mod, "resolve_canonical_spectral_state", server_product)
    out = await field_irrigation_recommendation(
        "fld_1", _REQ, user=SimpleNamespace(tenant_id="tenant-1")
    )
    assert out["spectral_confirmation"]["available"] is True
    assert any(e.startswith("spectral-confirmation:ndmi+msi") for e in out["evidence_ids"])


@pytest.mark.asyncio
async def test_no_spectral_escalation_when_msi_missing(monkeypatch):
    # قرار المستخدم: غياب أحد الدليلين ⇒ لا تأكيد ولا تصعيد (صدق: NDMI وحده لا يكفي).
    _patch(
        monkeypatch,
        _FakeConn(
            depletion_mm=60.0,
            spectral={"ndmi": 0.05, "msi": None, "ndmi_date": date(2026, 7, 8), "msi_date": None},
        ),
    )
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["spectral_confirmation"]["available"] is False
    assert out["spectral_confirmation"]["escalation_eligible"] is False


@pytest.mark.asyncio
async def test_lab_texture_is_measured_provenance(monkeypatch):
    # فحص تربة معتمَد بنسيج ⇒ TAW من نسيج مقيس، لا fallback.
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0, soil_texture="sandy_loam"))
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    prov = out["inputs"]["soil_provenance"]
    assert prov["texture"]["source"] == "lab_measured"
    assert prov["texture"]["value"] == "sandy_loam"
    assert prov["taw"]["source"] == "modelled_from_lab_texture"
    assert any(e.startswith("soil-lab-texture:") for e in out["evidence_ids"])


class _TextureRowsConn(_FakeConn):
    """Candidate texture rows, newest first, as the source query returns them."""

    def __init__(self, rows):
        super().__init__(depletion_mm=60.0)
        self._rows = rows

    async def fetch(self, sql, *a):
        if "FROM soil_lab_tests" in sql:
            return [
                {
                    "sampled_on": date(2026, 5, 1),
                    "result": {"texture": texture},
                    "age_days": 40.0,
                    "evidence_ref": ref,
                }
                for texture, ref in self._rows
            ]
        return await super().fetch(sql, *a)

    async def fetchrow(self, sql, *a):
        if "FROM soil_lab_tests" in sql:  # a single-row reader sees the newest row only
            rows = await self.fetch(sql, *a)
            return rows[0] if rows else None
        return await super().fetchrow(sql, *a)


@pytest.mark.asyncio
async def test_unrecognised_lab_texture_is_skipped_for_the_next_eligible_row(monkeypatch):
    rows = [("brownish, hard", "soil_lab_results:new"), ("clay", "soil_lab_tests:old")]
    _patch(monkeypatch, _TextureRowsConn(rows))
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["inputs"]["soil_provenance"]["texture"]["value"] == "clay"
    assert "soil-lab-texture:soil_lab_tests:old" in out["evidence_ids"]


@pytest.mark.asyncio
async def test_only_unrecognised_lab_texture_is_not_lab_measured(monkeypatch):
    _patch(monkeypatch, _TextureRowsConn([("brownish, hard", "soil_lab_results:new")]))
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["inputs"]["soil_provenance"]["texture"]["source"] == "unavailable_fallback"
    assert not any(e.startswith("soil-lab-texture:") for e in out["evidence_ids"])


@pytest.mark.asyncio
async def test_missing_lab_texture_fallback_lowers_confidence(monkeypatch):
    # لا فحص تربة ⇒ نسيج fallback عامّ ⇒ قيد مُعلَن + ثقة أخفض (لا اختلاق دقّة).
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0, soil_texture=None))
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    prov = out["inputs"]["soil_provenance"]
    assert prov["texture"]["source"] == "unavailable_fallback"
    assert prov["confidence_penalty"] >= 0.15
    assert any("not lab-measured" in lim for lim in out["limitations"])


@pytest.mark.asyncio
async def test_engine_down_fails_closed_no_local_et0(monkeypatch):
    # تعذّر المحرّك ⇒ dependency_unavailable، لا توصية، لا حساب ET0 محلّيّ بديل.
    from fastapi import HTTPException

    _patch(
        monkeypatch,
        _FakeConn(depletion_mm=60.0),
        engine_raises=HTTPException(status_code=502, detail="weather-service down"),
    )
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["status"] == "dependency_unavailable"
    assert out["recommendation"] is None
    assert any("fail-closed" in lim for lim in out["limitations"])


_REQ_AUTO = FieldIrrigationRequest(policy="water_saving")  # لا حرارة ⇒ جلب تلقائيّ (والمطر معه)


@pytest.mark.asyncio
async def test_auto_fetch_weather_is_primary_path(monkeypatch):
    # بلا حرارة في الطلب ⇒ الطقس يُجلَب آليّاً من المحرّك (المسار الأساسيّ D.2c).
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0))

    async def _snap(_lat, _lon):
        return {
            "t_min_c": 17.0,
            "t_max_c": 33.0,
            "wind_2m_ms": 2.0,
            "solar_rad_mj_m2": 22.0,
            "rh_mean_pct": None,
            # المطرُ جزءٌ من اللقطة: بدونه يرفض المسارُ التوصيةَ بدل أن يحسبها على صفر.
            "rain_recent_mm": 0.0,
            "forecast_rain_mm": 3.0,
            "day_of_year": 191,
            "valid_time": "2026-07-10",
            "source": "weather-engine-forecast",
        }

    monkeypatch.setattr(mod, "_field_weather_snapshot", _snap)
    out = await field_irrigation_recommendation("fld_1", _REQ_AUTO, user=object())
    assert out["status"] == "recommendation_ready"
    assert out["weather"]["source"] == "weather-engine-forecast"
    assert out["weather"]["valid_time"] == "2026-07-10"
    assert out["weather"]["day_of_year"] == 191


@pytest.mark.asyncio
async def test_manual_weather_is_flagged_override(monkeypatch):
    # تمرير حرارة يدويّاً ⇒ يُعلَن كتجاوز (ليس المسار الأساسيّ).
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0))
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["weather"]["source"] == "manual_override"
    assert any("manual weather override" in lim for lim in out["limitations"])


@pytest.mark.asyncio
async def test_weather_engine_down_fails_closed(monkeypatch):
    from fastapi import HTTPException

    _patch(monkeypatch, _FakeConn(depletion_mm=60.0))

    async def _down(_lat, _lon):
        raise HTTPException(status_code=503, detail="forecast down")

    monkeypatch.setattr(mod, "_field_weather_snapshot", _down)
    out = await field_irrigation_recommendation("fld_1", _REQ_AUTO, user=object())
    assert out["status"] == "dependency_unavailable"
    assert out["recommendation"] is None
    assert any("fail-closed" in lim for lim in out["limitations"])


@pytest.mark.asyncio
async def test_default_is_not_submitted(monkeypatch):
    # لا submit ⇒ المرشَّح غير مُقدَّم (approval_state=not_submitted) — «اروِ» ليس نهائيّاً.
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0))
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["approval_state"] == "not_submitted"
    assert out["decision_id"] is None


@pytest.mark.asyncio
async def test_submit_to_decision_is_pending_approval(monkeypatch):
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0), engine=_pm_et0_product())

    async def _submit(payload, _tenant):
        # **عقدُ المُسجِّل هو المقيس** — لا شكلٌ يخصّ هذا المسار. كان يُرسَل
        # `recommendation` و`status` وهما حقلان لا يقرؤهما `record_decision`، فتُحفَظ
        # قيمةٌ فارغة ويُعلَن `pending_approval` محلّيّاً من غياب استثناء.
        assert payload["decision_type"] == "irrigation"
        assert payload["stage"] == "candidate"
        assert payload["decision_value"]["status"] == "pending_approval"
        assert payload["decision_value"]["approval_required"] is True
        assert "status" not in payload, "حقلٌ لا يقرؤه المُسجِّل يُحفَظ فارغاً"
        return {
            "decision_id": payload["decision_id"],
            "tenant_id": str(_tenant or ""),
            "authoritative": True,
            "persisted": True,
            "stage": "candidate",
        }

    monkeypatch.setattr(mod, "_submit_candidate_to_decision", _submit)
    req = FieldIrrigationRequest(policy="water_saving", submit_to_decision=True)

    async def _snap(_lat, _lon):
        return {
            "t_min_c": 17.0,
            "t_max_c": 33.0,
            "wind_2m_ms": 2.0,
            "solar_rad_mj_m2": 22.0,
            "rh_mean_pct": 50.0,
            # المطرُ جزءٌ من اللقطة: بدونه يرفض المسارُ التوصيةَ بدل أن يحسبها على صفر.
            "rain_recent_mm": 0.0,
            "forecast_rain_mm": 3.0,
            "day_of_year": 191,
            "valid_time": "2026-07-10",
            "source": "weather-engine-forecast",
        }

    monkeypatch.setattr(mod, "_field_weather_snapshot", _snap)
    out = await field_irrigation_recommendation("fld_1", req, user=object())
    assert out["approval_state"] == "pending_approval"
    assert out["decision_id"].startswith("dec_irr_")


@pytest.mark.asyncio
async def test_submit_decision_service_down_is_flagged(monkeypatch):
    from fastapi import HTTPException

    _patch(monkeypatch, _FakeConn(depletion_mm=60.0), engine=_pm_et0_product())

    async def _down(_payload, _tenant):
        raise HTTPException(status_code=502, detail="decision-service down")

    async def _snap(_lat, _lon):
        return {
            "t_min_c": 17.0,
            "t_max_c": 33.0,
            "wind_2m_ms": 2.0,
            "solar_rad_mj_m2": 22.0,
            "rh_mean_pct": 50.0,
            # المطرُ جزءٌ من اللقطة: بدونه يرفض المسارُ التوصيةَ بدل أن يحسبها على صفر.
            "rain_recent_mm": 0.0,
            "forecast_rain_mm": 3.0,
            "day_of_year": 191,
            "valid_time": "2026-07-10",
            "source": "weather-engine-forecast",
        }

    monkeypatch.setattr(mod, "_submit_candidate_to_decision", _down)
    monkeypatch.setattr(mod, "_field_weather_snapshot", _snap)
    req = FieldIrrigationRequest(policy="water_saving", submit_to_decision=True)
    out = await field_irrigation_recommendation("fld_1", req, user=object())
    # فشل التقديم لا يُلفَّق نجاحاً — يُعلَن submit_unavailable، والمرشَّح ما زال يُعرَض.
    assert out["approval_state"] == "submit_unavailable"
    assert out["decision_id"] is None
    assert any("not submitted" in lim for lim in out["limitations"])


@pytest.mark.asyncio
async def test_missing_depletion_is_insufficient(monkeypatch):
    _patch(monkeypatch, _FakeConn(depletion_mm=None))
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["status"] == "insufficient_data"
    assert out["recommendation"] is None
    assert "missing_depletion_mm" in out["limitations"]


@pytest.mark.asyncio
async def test_depletion_exceeds_taw_is_inconsistent(monkeypatch):
    # Dr ضخم يتجاوز أيّ TAW معقول ⇒ inconsistent_state، لا توصية، لا قصّ.
    _patch(monkeypatch, _FakeConn(depletion_mm=9999.0))
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["status"] == "inconsistent_state"
    assert out["recommendation"] is None
    assert "depletion_exceeds_taw" in out["limitations"]


# ─── المطر المفقود ≠ صفر ────────────────────────────────────────────────


@pytest.mark.asyncio
async def test_missing_rain_refuses_instead_of_assuming_no_rain(monkeypatch):
    """لقطةٌ بلا مطر ⇒ ``dependency_unavailable``، لا توصيةٌ محسوبةٌ على «لا مطر».

    **العطل المقيس:** كان هذا المسار لا يمرّر المطرَ إلى ``recommend_irrigation``
    البتّة، فتأخذه النواةُ ``0.0`` بحكم توقيعها. والصفرُ يُنقِص المطروحَ من الحاجة
    فترتفع الكمّيّة — أي أنّ الانحيازَ في اتّجاه **الإذن بالريّ**، وهو الاتّجاه الذي
    يُغرِق حقلاً؛ ولا يظهر في المخرَج ما يقول إنّ المطرَ لم يُعرَف.
    """
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0))

    async def _snap(_lat, _lon):
        return {
            "t_min_c": 17.0,
            "t_max_c": 33.0,
            "wind_2m_ms": 2.0,
            "solar_rad_mj_m2": 22.0,
            "rh_mean_pct": None,
            "rain_recent_mm": None,  # المحرّك لم يُعطِ مطرَ اليوم
            "forecast_rain_mm": 3.0,
            "day_of_year": 191,
            "valid_time": "2026-07-10",
            "source": "weather-engine-forecast",
        }

    monkeypatch.setattr(mod, "_field_weather_snapshot", _snap)
    out = await field_irrigation_recommendation("fld_1", _REQ_AUTO, user=object())
    assert out["status"] == "dependency_unavailable"
    assert out["recommendation"] is None
    assert any("المطر" in lim for lim in out["limitations"]), out["limitations"]


@pytest.mark.asyncio
async def test_manual_temperature_override_without_rain_also_refuses(monkeypatch):
    """التجاوزُ اليدويّ لا يفتح باباً خلفيّاً.

    لولا هذه الحالة لصار «تجاوزُ حرارة» يُسقِط المطرَ ضمناً إلى صفر، فيكون المسارُ
    الاحتياطيّ **أكثرَ إذناً بالريّ** من الأساسيّ — وهو عكسُ ما يُنتظَر من تجاوزٍ يدويّ.
    """
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0))
    req = FieldIrrigationRequest(t_min_c=18.0, t_max_c=34.0, policy="water_saving")
    out = await field_irrigation_recommendation("fld_1", req, user=object())
    assert out["status"] == "dependency_unavailable"
    assert out["recommendation"] is None


@pytest.mark.asyncio
async def test_recent_rain_reaches_the_policy_and_lowers_the_amount(monkeypatch):
    """شاهدٌ موجب: المطرُ الأخير **يصل** النواةَ ويُغيّر الرقم.

    رفضُ الغياب وحدَه لا يُثبِت أنّ الحاضرَ يُستعمَل — مسارٌ يرفض ``None`` ثمّ يهمل
    القيمةَ يمرّ بحالتَي الرفض أعلاه وهو معطوب. فالمقيسُ هنا **الفرق**.

    **وقيدان مُعلَنان، مقيسان أثناء كتابة هذه الحالة — لا يُصلَحان هنا:**

    (١) ``irrigation_advice`` يقول صراحةً إنّ **المطر المتوقّع لا يدخل في الكمّيّة**؛
    يخفض الإلحاح ويؤخّر التوقيت. فصياغةٌ تنتظر نقصانَ الكمّيّة منه كانت ستُثبِّت
    سلوكاً لا وجودَ له — واحمرّت هذه الحالةُ عليه أوّلَ مرّة فكُشِف.

    (٢) وعلى **هذا المسار** المتوقّعُ خامدٌ تماماً: ٢٥ مم خلال ٤٨ ساعة لا تُغيّر شيئاً
    في الاستجابة — ``urgency`` يقودها الاستنزاف/الإجهاد لا المطر، و``timing_ar``
    و``rationale_ar`` (وفيهما «انتظِر قبل الريّ») **لا يُصدَّران أصلاً**. أي أنّ
    المزارع يُوصى بملء ≈٤٨ مم عشيّةَ مطرٍ متوقَّعٍ لا يُذكَر له. مسجَّلٌ فجوةً؛
    وتعديلُ قرار الإطلاق قرارٌ زراعيّ لا يُتَّخذ داخل شريحةِ إصلاحِ مُدخَل.
    """
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0))

    async def _run(recent: float) -> dict:
        async def _snap(_lat, _lon):
            return {
                "t_min_c": 17.0,
                "t_max_c": 33.0,
                "wind_2m_ms": 2.0,
                "solar_rad_mj_m2": 22.0,
                "rh_mean_pct": None,
                "rain_recent_mm": recent,
                "forecast_rain_mm": 0.0,
                "day_of_year": 191,
                "valid_time": "2026-07-10",
                "source": "weather-engine-forecast",
            }

        monkeypatch.setattr(mod, "_field_weather_snapshot", _snap)
        out = await field_irrigation_recommendation("fld_1", _REQ_AUTO, user=object())
        assert out["status"] == "recommendation_ready"
        return out["recommendation"]

    dry = await _run(0.0)
    rained = await _run(20.0)
    assert dry["net_irrigation_mm"] > 0.0, "الحالةُ الجافّة لا تُنتِج كمّيّةً — لا فرقَ يُقاس"
    assert rained["net_irrigation_mm"] < dry["net_irrigation_mm"], (
        "مطرٌ أخيرٌ أكبر لم يُنقِص الكمّيّة — القيمةُ لا تصل النواة"
    )


# ─── حجزُ المطر المتوقَّع، وشاهدُ الحفظ ──────────────────────────────────


def _snap_forecast(rain_forecast: float):
    async def _snap(_lat, _lon):
        return {
            "t_min_c": 17.0,
            "t_max_c": 33.0,
            "wind_2m_ms": 2.0,
            "solar_rad_mj_m2": 22.0,
            "rh_mean_pct": 50.0,
            "rain_recent_mm": 0.0,
            "forecast_rain_mm": rain_forecast,
            "day_of_year": 191,
            "valid_time": "2026-07-10",
            "source": "weather-engine-forecast",
        }

    return _snap


@pytest.mark.asyncio
async def test_forecast_rain_hold_withholds_the_release_decision(monkeypatch):
    """حكمان متعارضان ⇒ **امتناع**، لا أمرُ ريّ.

    **المقيسُ قبل هذه الشريحة:** باستنزافٍ فوق العتبة، `forecast_rain_mm=25` لا تُغيّر
    حرفاً — `should_irrigate=True` و`target_refill_mm=48.0` و`urgency=moderate`. أي
    يُوصى بملءٍ عشيّةَ مطرٍ **لا يُذكَر للمزارع**، لأنّ `timing_ar`/`rationale_ar` — وهما
    الموضعان الوحيدان اللذان يذكرانه — لم يكونا يُصدَّران، و`urgency` يبتلعه الاستنزاف.

    **ولا حكمَ زراعيّاً جديداً هنا:** العتبةُ (٥مم/٤٨ساعة) هي عتبةُ `irrigation_advice`
    منذ كُتِبت، والمستخرَجُ نتيجتُها لا قاعدةٌ ثانية. واجتماعُها مع قرار الاستنزاف يُنتِج
    `None` — وهو **نفسُ ما تعنيه `None`** في هذا الحقل أصلاً: لا قرارَ مُختلَق.
    """
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0))
    monkeypatch.setattr(mod, "_field_weather_snapshot", _snap_forecast(25.0))
    out = await field_irrigation_recommendation("fld_1", _REQ_AUTO, user=object())

    rec = out["recommendation"]
    assert out["status"] == "recommendation_ready"
    assert rec["should_irrigate"] is None, "أمرُ ريٍّ صدر رغم مطرٍ متوقَّعٍ يؤجّله"
    assert rec["target_refill_mm"] is None
    assert rec["trigger_reason"] == "forecast_rain_hold_requires_reassessment"
    assert rec["forecast_hold"] is True
    # الاحتياجُ يبقى **معلومةً حسابيّة**: امتناعٌ عن الأمر لا حجبٌ للقياس.
    assert rec["net_irrigation_mm"] > 0
    # والسببُ يبلغ المزارع — حجزٌ صامتٌ أسوأ من أمرٍ خاطئ لأنّه لا يُراجَع.
    assert "مطر متوقّع" in rec["rationale_ar"]
    assert rec["timing_ar"]


@pytest.mark.asyncio
async def test_without_the_hold_the_release_decision_still_fires(monkeypatch):
    """الشاهدُ الموجب: الحجزُ مشروطٌ لا دائم — بلا مطرٍ متوقَّعٍ يبقى القرار كما كان."""
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0))
    monkeypatch.setattr(mod, "_field_weather_snapshot", _snap_forecast(0.0))
    out = await field_irrigation_recommendation("fld_1", _REQ_AUTO, user=object())

    rec = out["recommendation"]
    assert rec["should_irrigate"] is True
    assert rec["trigger_reason"] == "depletion_at_or_above_trigger"
    assert rec["forecast_hold"] is False
    assert rec["target_refill_mm"] is not None


@pytest.mark.asyncio
async def test_the_hold_blocks_submission_to_decision_service(monkeypatch):
    """لا يُقدَّم مرشَّحٌ لا قرارَ فيه — وإلّا كان سجلَّ موافقةٍ على امتناع."""
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0), engine=_pm_et0_product())
    monkeypatch.setattr(mod, "_field_weather_snapshot", _snap_forecast(25.0))

    called = False

    async def _submit(_payload, _tenant):
        nonlocal called
        called = True
        return {"decision_id": "dec_should_not_happen"}

    monkeypatch.setattr(mod, "_submit_candidate_to_decision", _submit)
    req = FieldIrrigationRequest(policy="water_saving", submit_to_decision=True)
    out = await field_irrigation_recommendation("fld_1", req, user=object())

    assert called is False, "قُدِّم مرشَّحٌ أثناء حجز المطر"
    assert out["approval_state"] == "blocked_forecast_rain_hold"
    assert out["decision_id"] is None


@pytest.mark.asyncio
async def test_submission_without_proof_of_persistence_is_not_pending_approval(monkeypatch):
    """ردٌّ بلا شاهدِ حفظٍ ⇒ **لا** ``pending_approval``.

    نقطةُ التسجيل لا تُعيد `status`، فاستنتاجُه محلّيّاً من غياب استثناء كان يُعلِن
    نجاحاً لم يُثبَت — ويصير للمزارع «قُدِّم للموافقة» وقد لا يكون شيءٌ قد حُفِظ.
    """
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0), engine=_pm_et0_product())
    monkeypatch.setattr(mod, "_field_weather_snapshot", _snap_forecast(0.0))

    async def _submit(_payload, _tenant):
        return {"decision_id": "dec_123"}  # بلا authoritative/persisted/stage

    monkeypatch.setattr(mod, "_submit_candidate_to_decision", _submit)
    req = FieldIrrigationRequest(policy="water_saving", submit_to_decision=True)
    out = await field_irrigation_recommendation("fld_1", req, user=object())

    assert out["approval_state"] == "submit_unproven"
    assert out["decision_id"] is None
    assert any("fail-closed" in lim for lim in out["limitations"])


# ── IRRIGATION-CANDIDATE-HAS-NO-LINEAGE-01 ─────────────────────────────────────────────
async def _snap_dry(_lat, _lon):
    return {
        "t_min_c": 17.0,
        "t_max_c": 33.0,
        "wind_2m_ms": 2.0,
        "solar_rad_mj_m2": 22.0,
        "rh_mean_pct": 50.0,
        "rain_recent_mm": 0.0,
        "forecast_rain_mm": 0.0,
        "day_of_year": 191,
        "valid_time": "2026-07-10",
        "source": "weather-engine-forecast",
    }


class _TenantUser:
    tenant_id = "tenant-irr"
    user_id = "u-irr"
    username = "u-irr"


@pytest.mark.asyncio
async def test_submitted_candidate_carries_content_lineage_and_a_deterministic_id(monkeypatch):
    import hashlib
    import json

    _patch(monkeypatch, _FakeConn(depletion_mm=60.0), engine=_pm_et0_product())
    seen: list[dict] = []

    async def _submit(payload, _tenant):
        seen.append(payload)
        return {
            "decision_id": payload["decision_id"],
            "tenant_id": str(_tenant or ""),
            "authoritative": True,
            "persisted": True,
            "stage": "candidate",
        }

    monkeypatch.setattr(mod, "_submit_candidate_to_decision", _submit)
    monkeypatch.setattr(mod, "_field_weather_snapshot", _snap_dry)
    req = FieldIrrigationRequest(policy="water_saving", submit_to_decision=True)
    out1 = await field_irrigation_recommendation("fld_1", req, user=_TenantUser())
    out2 = await field_irrigation_recommendation("fld_1", req, user=_TenantUser())

    value = seen[0]["decision_value"]
    body = {k: v for k, v in value.items() if k not in ("content_digest", "candidate_lineage_id")}
    digest = hashlib.sha256(
        json.dumps(body, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()
    assert value["content_digest"] == digest
    assert value["candidate_lineage_id"] == "irr_" + digest[:16]
    assert value["recommendation"]["should_irrigate"] is True
    assert value["provenance"]["et0_product"] == out1["et0"]
    assert value["calibrated"] is False  # accepted PM inputs are not field calibration
    assert seen[0]["season_id"] == value["season_id"]  # AC-6 identity at the top level
    # Same content ⇒ same decision id ⇒ a resubmit is a replay, not a second candidate.
    assert seen[0]["decision_id"] == seen[1]["decision_id"] == out1["decision_id"]
    assert out1["approval_state"] == out2["approval_state"] == "pending_approval"


@pytest.mark.asyncio
async def test_submitted_candidate_carries_typed_decision_provenance(monkeypatch):
    from api.irrigation_recommendation_policy import (
        IRRIGATION_CONFIDENCE_METHOD,
        IRRIGATION_RULE_VERSION,
    )

    _patch(monkeypatch, _FakeConn(depletion_mm=60.0), engine=_pm_et0_product())
    seen: list[dict] = []

    async def _submit(payload, _tenant):
        seen.append(payload)
        return {
            "decision_id": payload["decision_id"],
            "tenant_id": str(_tenant or ""),
            "authoritative": True,
            "persisted": True,
            "stage": "candidate",
        }

    monkeypatch.setattr(mod, "_submit_candidate_to_decision", _submit)
    monkeypatch.setattr(mod, "_field_weather_snapshot", _snap_dry)
    req = FieldIrrigationRequest(policy="water_saving", submit_to_decision=True)
    await field_irrigation_recommendation("fld_1", req, user=_TenantUser())

    provenance = seen[0]["provenance"]
    assert provenance["model_or_rule_version"] == IRRIGATION_RULE_VERSION
    assert provenance["confidence_method"] == IRRIGATION_CONFIDENCE_METHOD
    assert provenance["policy_version"].startswith("irrigation-policy:water_saving/salinity:")
    assert provenance["evidence_refs"] == seen[0]["decision_value"]["evidence_ids"]
    assert provenance["producer_id"] and provenance["explanation"]


@pytest.mark.asyncio
async def test_zero_fallback_et0_is_preserved_as_advisory(monkeypatch):
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0), engine=_fake_et0_product(et0_mm=0.0))
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["status"] == "recommendation_ready"
    assert out["et0"]["et0_mm"] == 0.0
    assert out["et0"]["method"] == "hargreaves_fallback"
    assert out["approval_state"] == "not_submitted"
    assert out["calibrated"] is False


@pytest.mark.parametrize(
    "method,quality",
    [
        ("hargreaves_fallback", "degraded"),
        ("hargreaves_fallback", "validated"),
        ("fao56_penman_monteith", "degraded"),
        ("fao56_penman_monteith", None),
    ],
)
@pytest.mark.asyncio
async def test_degraded_et0_blocks_decision_submission_without_writes(monkeypatch, method, quality):
    product = _fake_et0_product(
        method=method, quality_status=quality, invalid_inputs=["rh_mean_pct"]
    )
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0), engine=product)
    monkeypatch.setattr(mod, "_field_weather_snapshot", _snap_dry)

    async def forbidden(*_args, **_kwargs):
        raise AssertionError("advisory-only ET0 must not persist or submit")

    monkeypatch.setattr(mod, "_submit_candidate_to_decision", forbidden)
    monkeypatch.setattr(mod, "persist_manual_specification", forbidden)
    monkeypatch.setattr(mod, "build_manual_source", forbidden)
    req = FieldIrrigationRequest(policy="water_saving", submit_to_decision=True)
    out = await field_irrigation_recommendation("fld_1", req, user=_TenantUser())
    assert out["status"] == "recommendation_ready"
    assert out["recommendation"]["should_irrigate"] is True
    assert out["approval_state"] == "blocked_et0_advisory_only"
    assert out["decision_id"] is None
    assert out["et0"]["invalid_inputs"] == ["rh_mean_pct"]
    assert any("et0_advisory_only" in limit for limit in out["limitations"])


@pytest.mark.asyncio
async def test_both_irrigation_endpoints_pass_authenticated_tenant_to_et0(monkeypatch):
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0))
    seen = []

    async def engine(**kwargs):
        seen.append(kwargs)
        return _pm_et0_product()

    monkeypatch.setattr(mod, "_engine_et0", engine)
    await field_irrigation_recommendation("fld_1", _REQ, user=_TenantUser())
    request = mod.IrrigationRecommendationRequest(
        t_min_c=18.0, t_max_c=34.0, rain_recent_mm=0.0, forecast_rain_mm=0.0
    )
    generic = await mod.irrigation_recommendation(request, user=_TenantUser())
    assert len(seen) == 2
    assert all(kwargs["tenant_id"] == "tenant-irr" for kwargs in seen)
    assert generic["et0"]["method"] == "fao56_penman_monteith"
    assert generic["et0"]["missing_inputs"] == []
    assert generic["calibrated"] is False


@pytest.mark.asyncio
async def test_a_candidate_that_does_not_recommend_irrigation_is_not_submitted(monkeypatch):
    _patch(monkeypatch, _FakeConn(depletion_mm=5.0), engine=_pm_et0_product())
    called = []

    async def _submit(payload, _tenant):
        called.append(payload)
        return {}

    monkeypatch.setattr(mod, "_submit_candidate_to_decision", _submit)
    monkeypatch.setattr(mod, "_field_weather_snapshot", _snap_dry)
    req = FieldIrrigationRequest(policy="water_saving", submit_to_decision=True)
    out = await field_irrigation_recommendation("fld_1", req, user=_TenantUser())
    assert out["recommendation"]["should_irrigate"] is False
    assert out["approval_state"] == "blocked_not_recommending_irrigation"
    assert called == []


@pytest.mark.asyncio
async def test_a_candidate_requiring_expert_review_is_not_submitted(monkeypatch):
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0), engine=_pm_et0_product())
    real = mod.recommend_irrigation

    def _expert(**kw):
        return {**real(**kw), "requires_expert_review": True}

    called = []

    async def _submit(payload, _tenant):
        called.append(payload)
        return {}

    monkeypatch.setattr(mod, "recommend_irrigation", _expert)
    monkeypatch.setattr(mod, "_submit_candidate_to_decision", _submit)
    monkeypatch.setattr(mod, "_field_weather_snapshot", _snap_dry)
    req = FieldIrrigationRequest(policy="water_saving", submit_to_decision=True)
    out = await field_irrigation_recommendation("fld_1", req, user=_TenantUser())
    assert out["approval_state"] == "blocked_requires_expert_review"
    assert called == []


# ── UNRECORDED-IRRIGATION-READ-AS-ZERO-APPLIED-WATER-01 ─────────────────────────────
#
# قيدٌ آليٌّ بلا صفِّ ريّ استنزافُه حدٌّ أعلى — الريُّ فيه صفرٌ لأنّه مجهول. ثقتُه هبطت
# في القيد (0.4) ولم يكن المخرَجُ يقول **لماذا**: لا اسمَ للحالة ولا قيدَ مُعلَن.


@pytest.mark.unit
@pytest.mark.asyncio
async def test_unrecorded_irrigation_is_named_not_read_as_zero(monkeypatch):
    _patch(
        monkeypatch,
        _FakeConn(depletion_mm=60.0, confidence=0.4, decision="auto:irrigation_unobserved"),
    )
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["inputs"]["applied_water_status"] == "unrecorded"
    assert any(lim.startswith("applied_water_unrecorded") for lim in out["limitations"]), out[
        "limitations"
    ]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_recorded_irrigation_has_no_applied_water_limitation(monkeypatch):
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0, confidence=0.4, decision="auto:daily_balance"))
    recorded = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert recorded["inputs"]["applied_water_status"] == "recorded"
    assert not any(lim.startswith("applied_water_") for lim in recorded["limitations"])
    # والقيدُ خصم الثقةَ أصلاً: التسميةُ لا تخصمها مرّةً ثانية.
    _patch(
        monkeypatch,
        _FakeConn(depletion_mm=60.0, confidence=0.4, decision="auto:irrigation_unobserved"),
    )
    unrecorded = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    # استنزافٌ فوق الصفر على ريٍّ مجهول حدٌّ أعلى ⇒ لا توصية (أدناه). أمّا الصفرُ فمضبوط
    # (الحقيقيّ ∈ [0, 0]) فتُنتَج التوصية — بالثقة نفسِها.
    assert unrecorded["recommendation"] is None
    _patch(monkeypatch, _FakeConn(depletion_mm=0.0, confidence=0.4, decision="auto:daily_balance"))
    recorded_zero = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    _patch(
        monkeypatch,
        _FakeConn(depletion_mm=0.0, confidence=0.4, decision="auto:irrigation_unobserved"),
    )
    unrecorded_zero = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert unrecorded_zero["status"] == "recommendation_ready"
    assert unrecorded_zero["inputs"]["depletion_mm"] == 0.0
    assert unrecorded_zero["confidence"] == recorded_zero["confidence"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_unknown_applied_water_declares_absence_not_a_forward_depletion(monkeypatch):
    """شرطُ الإغلاق (أ): صفرُ صفوفِ ريّ ⇒ مجهول ⇒ لا ``depletion_mm`` ولا كمّيّةُ ريّ.

    كان القيدُ الآليّ بلا صفِّ ريّ يُنتِج توصيةً بكمّيّةٍ مبنيّةٍ على استنزافٍ هو **حدٌّ أعلى**
    (الريُّ قُرِئ صفراً) — إفراطٌ في الريّ بالاتّجاه المعروف. الآن: غيابٌ مُعلَن.
    """
    _patch(
        monkeypatch,
        _FakeConn(depletion_mm=60.0, confidence=0.4, decision="auto:irrigation_unobserved"),
    )
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["status"] == "insufficient_data"
    assert out["recommendation"] is None and out["confidence"] is None
    assert out["inputs"]["depletion_mm"] is None
    assert out["inputs"]["depletion_upper_bound_mm"] == 60.0
    assert out["inputs"]["irrigation_known"] is False
    assert "applied_water_unknown_depletion_is_upper_bound" in out["limitations"]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_held_field_is_told_why_and_what_frees_it(monkeypatch):
    from api import water_ledger_auto

    reasons = ["entry_order_not_kept:2026-11-05", "irrigation_run:7"]

    async def runs(_conn, _field_id):
        return {"blocking": reasons, "carried_unmeasured": []}

    monkeypatch.setattr(water_ledger_auto, "provisional_automatic_runs", runs)
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0, decision="auto:daily_balance"))
    held = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert held["status"] == "insufficient_data" and held["recommendation"] is None
    assert held["inputs"]["applied_water_status"] == "volume_untracked"
    hold = held["inputs"]["applied_water_hold"]
    assert hold["field_id"] == "fld_1" and hold["freed_by"] == "new_depletion_entry"
    assert [r["code"] for r in hold["reasons"]] == ["entry_order_not_kept", "water_not_in_balance"]
    assert any(hold["message_ar"] in lim for lim in held["limitations"])

    reasons.clear()
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0, decision="auto:daily_balance"))
    free = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert free["inputs"]["applied_water_hold"] is None and free["recommendation"] is not None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_recorded_day_over_unrecorded_days_inherits_the_unknown(monkeypatch):
    """العلَمُ يوميٌّ لا يرث — يومٌ مُسجَّلٌ فوق أيّامٍ بلا سجلّ يبقى استنزافُه حدّاً أعلى."""
    _patch(
        monkeypatch,
        _FakeConn(
            depletion_mm=55.0,
            decision="auto:daily_balance",
            history=[
                {"depletion_mm": 58.0, "decision": "auto:irrigation_unobserved"},
                {"depletion_mm": 10.0, "decision": "auto:bootstrap_assumed_field_capacity"},
            ],
        ),
    )
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["inputs"]["applied_water_status"] == "inherited_unknown"
    assert out["inputs"]["irrigation_known"] is False
    assert out["recommendation"] is None
    assert any(lim.startswith("applied_water_inherited_unknown") for lim in out["limitations"])


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_recorded_chain_to_its_anchor_still_recommends(monkeypatch):
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0, decision="auto:daily_balance"))
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["status"] == "recommendation_ready"
    assert out["inputs"]["irrigation_known"] is True
    assert out["inputs"]["depletion_mm"] == 60.0
    assert out["inputs"]["depletion_upper_bound_mm"] is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_a_manual_ledger_entry_is_not_claimed_recorded(monkeypatch):
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0, decision="manual entry"))
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["inputs"]["applied_water_status"] is None


@pytest.mark.unit
@pytest.mark.asyncio
async def test_engine_rejected_field_weather_fails_closed_with_named_inputs(monkeypatch):
    """المحرّك رفض طقسَ الحقل (``et0_mm=None``) ⇒ لا توصية ولا ``float(None)`` ⇒ 500."""
    rejected = _fake_et0_product(
        et0_mm=None,
        method="insufficient",
        quality_status="invalid",
        invalid_inputs=["t_max_c", "t_min_c"],
        limitations=["t_max_c rejected: t_max_c < t_min_c"],
    )
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0), engine=rejected)
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["status"] == "dependency_unavailable"
    assert out["recommendation"] is None and out["confidence"] is None
    assert out["invalid_inputs"] == ["t_max_c", "t_min_c"]
    assert "t_max_c rejected: t_max_c < t_min_c" in out["limitations"]
    assert any("fail-closed" in lim for lim in out["limitations"])
    assert not any(e.startswith("weather-engine-et0:") for e in out["evidence_ids"])


@pytest.mark.unit
@pytest.mark.asyncio
async def test_g1_late_stage_uses_daily_fao56_kc_not_kc_end(monkeypatch):
    # G1: قمح يوم 92 (أوّل late). كان Kc = Kc_end (0.40) لكامل المرحلة ⇒ 5.1×0.40 = 2.0 مم؛
    # منحنى FAO-56 (Eq.66) يهبط خطّيّاً من Kc_mid ⇒ Kc(92) = 1.10 ⇒ 5.1×1.10 = 5.6 مم.
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0), stage="late")

    async def _ctx_day92(_conn, _field_id):
        return (16.0, 44.9, "wheat", "late", 92)

    monkeypatch.setattr(mod, "_field_weather_context", _ctx_day92)
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["status"] == "recommendation_ready"
    assert out["recommendation"]["net_irrigation_mm"] == pytest.approx(5.6, abs=0.05)


@pytest.mark.unit
@pytest.mark.asyncio
async def test_g1_workspace_irrigation_advice_wheat_day_92(monkeypatch):
    # G1 على واجهة مساحة الحقل (ما يراه المزارع): قمح يوم 92، ET₀=6، بلا مطر.
    # كان 2.4 مم «low» (Kc_end لكامل late)؛ منحنى FAO-56 ⇒ Kc 1.10 ⇒ 6.6 مم «moderate».
    import api.routers.field_workspace_weather as wmod

    @contextlib.asynccontextmanager
    async def _tc(_user):
        yield object()

    async def _ctx(_conn, _field_id):
        return (16.0, 44.9, "wheat", "late", 92)

    async def _no_soil(_conn, _field_id, **_kw):
        return None

    async def _forecast(_lat, _lon, days=3):
        return {"days": [{"et0_mm": 6.0, "precipitation_mm": 0.0}] * 3}

    async def _current(_lat, _lon):
        return {"precipitation_mm": 0.0}

    monkeypatch.setattr(wmod, "tenant_connection", _tc)
    monkeypatch.setattr(wmod, "_field_weather_context", _ctx)
    monkeypatch.setattr(wmod, "_latest_soil_moisture", _no_soil)
    monkeypatch.setattr(wmod, "get_weather_forecast", _forecast)
    monkeypatch.setattr(wmod, "get_current_weather", _current)
    out = await wmod.field_irrigation_advice_facade("fld_1", user=object())
    assert out["kc_used"] == pytest.approx(1.10, abs=0.005)
    assert out["recommended_mm"] == pytest.approx(6.6)
    assert out["urgency"] == "moderate"


@pytest.mark.asyncio
@pytest.mark.parametrize("wrong", ["decision_id", "tenant_id"])
async def test_rejects_authentic_receipt_for_another_candidate_or_tenant(monkeypatch, wrong):
    from types import SimpleNamespace

    _patch(monkeypatch, _FakeConn(depletion_mm=60.0), engine=_pm_et0_product())
    monkeypatch.setattr(mod, "_field_weather_snapshot", _snap_forecast(0.0))

    async def submit(payload, tenant):
        receipt = {
            "decision_id": payload["decision_id"],
            "tenant_id": tenant,
            "authoritative": True,
            "persisted": True,
            "stage": "candidate",
        }
        receipt[wrong] = "another"
        return receipt

    monkeypatch.setattr(mod, "_submit_candidate_to_decision", submit)
    out = await field_irrigation_recommendation(
        "fld_1",
        FieldIrrigationRequest(policy="water_saving", submit_to_decision=True),
        user=SimpleNamespace(tenant_id="tenant-a", user_id="operator"),
    )
    assert out["approval_state"] == "submit_unproven"
    assert out["decision_id"] is None


def _capture_engine(monkeypatch, elevation):
    seen = {}

    async def _engine(**kw):
        seen.update(kw)
        return _pm_et0_product()

    async def _elev(_conn, _field_id):
        return elevation

    monkeypatch.setattr(mod, "_engine_et0", _engine)
    monkeypatch.setattr(mod, "_field_elevation_m", _elev)
    return seen


@pytest.mark.asyncio
async def test_et0_uses_the_fields_recorded_elevation_not_a_fixed_2000m(monkeypatch):
    """fields-16: كان كلُّ حقلٍ يُحسَب عند 2000م — تهامة كالمرتفعات."""
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0))
    seen = _capture_engine(monkeypatch, 2300.0)
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert seen["elevation_m"] == 2300.0, f"ET0 لم يُحسَب بارتفاع الحقل: {seen.get('elevation_m')}"
    assert not any("elevation unknown" in x for x in out["limitations"]), "ارتفاعٌ معلوم أُعلِن مجهولاً"


@pytest.mark.asyncio
async def test_unknown_elevation_is_passed_absent_and_declared(monkeypatch):
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0))
    seen = _capture_engine(monkeypatch, None)
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert seen["elevation_m"] is None, "ارتفاعٌ مجهول استُبدِل برقمٍ مفترَض"
    assert any("field elevation unknown" in x for x in out["limitations"]), (
        "غيابُ الارتفاع لم يُعلَن في التوصية"
    )


@pytest.mark.asyncio
async def test_forecast_rain_in_the_ledger_chain_lowers_confidence_with_a_reason(monkeypatch):
    """The ledger counts 25 mm of forecast rain the archive has not confirmed: depletion is a
    lower bound, so the candidate names it and its confidence is lowered."""
    wet = {
        "depletion_mm": 20.0,
        "decision": "auto:daily_balance",
        "created_by": "water-balance-auto",
        "rain_source": "forecast",
        "rain_mm": 25.0,
    }
    plain = _FakeConn(depletion_mm=60.0, decision="auto:daily_balance")
    _patch(monkeypatch, plain)
    base = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    boot = {"depletion_mm": 20.0, "decision": "auto:bootstrap_assumed_field_capacity"}
    flagged = _FakeConn(depletion_mm=60.0, decision="auto:daily_balance", history=[wet, boot])
    _patch(monkeypatch, flagged)
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["inputs"]["depletion_is_lower_bound"] is True
    assert out["inputs"]["forecast_rain_in_chain"]["forecast_rain_mm"] == 25.0
    assert any("forecast_rain" in str(x) for x in out["limitations"])
    assert out["confidence"] < base["confidence"]
    assert base["inputs"]["depletion_is_lower_bound"] is False


class _LedgerBasisConn(_FakeConn):
    """A worker ledger row that stores the TAW/RAW its depletion was computed on."""

    def __init__(self, *, taw_mm, raw_mm, decision="auto:daily_balance", **kw):
        super().__init__(decision=decision, **kw)
        self._taw, self._raw = taw_mm, raw_mm

    async def fetchrow(self, sql, *a):
        row = await super().fetchrow(sql, *a)
        if row is not None and "FROM water_ledger" in sql:
            row = {**row, "taw_mm": self._taw, "raw_mm": self._raw}
        return row


@pytest.mark.asyncio
@pytest.mark.parametrize("root_depth_m", [None, 0.4, 2.0])
async def test_trigger_uses_the_ledger_taw_raw_and_a_client_root_depth_cannot_flip_it(
    monkeypatch, root_depth_m
):
    """Ledger: canonical root zone TAW 180 mm, RAW 83.16 mm, Dr 82.2 mm ⇒ not yet due. The
    route recomputed TAW from texture at 0.6 m (or the request depth) with p=0.5 and said
    "irrigate now"; a 2 m request depth flipped it back."""
    conn = _LedgerBasisConn(depletion_mm=82.2, taw_mm=180.0, raw_mm=83.16, soil_texture="loam")
    _patch(monkeypatch, conn)
    req = _REQ.model_copy(update={"root_depth_m": root_depth_m})
    out = await field_irrigation_recommendation("fld_1", req, user=object())
    assert out["inputs"]["taw_mm"] == 180.0
    assert out["inputs"]["raw_fraction"] == pytest.approx(0.462)
    assert out["inputs"]["taw_source"] == "canonical_root_zone_profile"
    assert out["recommendation"]["should_irrigate"] is False
    ignored = any("client_root_depth_ignored" in str(x) for x in out["limitations"])
    assert ignored is (root_depth_m is not None)


@pytest.mark.asyncio
async def test_ledger_basis_due_when_dr_passes_the_ledger_raw(monkeypatch):
    conn = _LedgerBasisConn(depletion_mm=95.0, taw_mm=180.0, raw_mm=83.16, soil_texture="loam")
    _patch(monkeypatch, conn)
    out = await field_irrigation_recommendation("fld_1", _REQ, user=object())
    assert out["recommendation"]["should_irrigate"] is True


@pytest.mark.unit
@pytest.mark.asyncio
async def test_workspace_irrigation_advice_reads_the_root_zone_not_the_newest_depth(monkeypatch):
    """A wet 0–10 cm reading hid a dry 40–60 cm layer: the advice read the newest reading at
    any depth. The workspace irrigation input now asks for the root-zone (most limiting)
    reading, and that picker returns the dry layer."""
    from datetime import UTC, datetime, timedelta

    import api.routers.field_workspace_weather as wmod
    from api.soil_telemetry import pick_root_zone_soil_moisture

    asked = {}

    @contextlib.asynccontextmanager
    async def _tc(_user):
        yield object()

    async def _ctx(_conn, _field_id):
        return (16.0, 44.9, "wheat", "mid", 60)

    now = datetime.now(UTC)
    rows = [
        {
            "value": 85.0,
            "recorded_at": now - timedelta(minutes=10),
            "unit": "available_pct",
            "quality_status": "accepted",
            "depth_from_cm": 0,
            "depth_to_cm": 10,
        },
        {
            "value": 22.0,
            "recorded_at": now - timedelta(minutes=40),
            "unit": "available_pct",
            "quality_status": "accepted",
            "depth_from_cm": 40,
            "depth_to_cm": 60,
        },
    ]

    async def _soil(_conn, _field_id, **kw):
        asked.update(kw)
        return pick_root_zone_soil_moisture(rows) if kw.get("root_zone") else None

    async def _forecast(_lat, _lon, days=3):
        return {"days": [{"et0_mm": 6.0, "precipitation_mm": 0.0}] * 3}

    monkeypatch.setattr(wmod, "tenant_connection", _tc)
    monkeypatch.setattr(wmod, "_field_weather_context", _ctx)
    monkeypatch.setattr(wmod, "_latest_soil_moisture", _soil)
    monkeypatch.setattr(wmod, "get_weather_forecast", _forecast)
    out = await wmod.field_irrigation_advice_facade("fld_1", user=object())
    assert asked.get("root_zone") is True
    assert out["soil_moisture_pct"] == 22.0
    assert out["urgency"] == "high"  # the dry layer is below the critical threshold


# ── Unconfirmed forecast rain in the ledger chain: only "not due" is withheld, on the policy's
# own threshold (the same millimetre comparison recommend_irrigation makes) ──
_FORECAST_CHAIN = [
    {
        "depletion_mm": 20.0,
        "decision": "auto:daily_balance",
        "rain_source": "forecast",
        "rain_mm": 6.0,
        "ledger_date": date(2026, 7, 8),
    },
    {"depletion_mm": 20.0, "decision": "auto:bootstrap_assumed_field_capacity"},
]


def _req(policy):
    return FieldIrrigationRequest(
        t_min_c=18.0, t_max_c=34.0, policy=policy, rain_recent_mm=0.0, forecast_rain_mm=0.0
    )


async def _raw_mm(monkeypatch):
    _patch(monkeypatch, _FakeConn(depletion_mm=60.0))
    probe = await field_irrigation_recommendation("fld_1", _req("water_saving"), user=object())
    return probe["inputs"]["taw_mm"] * probe["inputs"]["raw_fraction"]


@pytest.mark.asyncio
async def test_not_due_on_unconfirmed_forecast_rain_is_withheld(monkeypatch):
    _patch(
        monkeypatch,
        _FakeConn(depletion_mm=1.0, decision="auto:daily_balance", history=_FORECAST_CHAIN),
    )
    out = await field_irrigation_recommendation("fld_1", _req("water_saving"), user=object())
    rec = out["recommendation"] or {}
    assert out["status"] == "insufficient_data", (
        out["inputs"].get("forecast_rain_in_chain"),
        rec.get("should_irrigate"),
        rec.get("trigger_reason"),
    )
    assert out["recommendation"] is None
    assert "not_due_unproven_forecast_rain" in out["limitations"]
    assert out["inputs"]["forecast_rain_in_chain"]["forecast_rain_mm"] == 6.0


@pytest.mark.asyncio
async def test_due_on_unconfirmed_forecast_rain_stands(monkeypatch):
    _patch(
        monkeypatch,
        _FakeConn(depletion_mm=60.0, decision="auto:daily_balance", history=_FORECAST_CHAIN),
    )
    out = await field_irrigation_recommendation("fld_1", _req("water_saving"), user=object())
    assert out["status"] == "recommendation_ready", out["limitations"]
    assert out["recommendation"]["should_irrigate"] is True
    assert "not_due_unproven_forecast_rain" not in out["limitations"]


@pytest.mark.asyncio
async def test_an_earlier_policy_trigger_is_honoured_under_forecast_rain(monkeypatch):
    """Risk-averse triggers at 0.8 x RAW: 0.9 x RAW is due for it, so nothing is withheld."""
    raw = await _raw_mm(monkeypatch)
    conn = _FakeConn(
        depletion_mm=round(0.9 * raw, 1), decision="auto:daily_balance", history=_FORECAST_CHAIN
    )
    _patch(monkeypatch, conn)
    out = await field_irrigation_recommendation("fld_1", _req("risk_averse"), user=object())
    assert out["status"] == "recommendation_ready", out["limitations"]
    assert out["recommendation"]["should_irrigate"] is True


@pytest.mark.asyncio
async def test_saved_raw_changes_the_next_trigger_and_is_recorded(monkeypatch):
    from datetime import UTC, datetime, timedelta
    from types import SimpleNamespace
    from uuid import uuid4

    from api.field_context import _season_stage

    sowing = date.today() - timedelta(days=75)
    stage = _season_stage("wheat", 75)

    override_id = uuid4()

    class CalibrationConn(_FakeConn):
        fraction = 0.30
        version = str(uuid4())
        saved_at = datetime(2026, 7, 1, tzinfo=UTC)
        stored_basis = False

        def revision(self):
            return f"{override_id}@{self.saved_at.isoformat()}"

        async def fetchrow(self, sql, *args):
            if "JOIN seasons s" in sql:
                return {"gov": "إب", "crops": ["wheat"], "cultivar": "test", "sowing_date": sowing}
            if "FROM calibration_override" in sql:
                # The validated regional override the activation was approved against.
                return {
                    "id": override_id,
                    "updated_at": self.saved_at,
                    "override_values": {"raw_fraction": self.fraction},
                }
            if "FROM calibration_audit" in sql:
                assert not self.stored_basis, "The ledger already owns the trigger basis"
                assert args[:3] == ("tenant-irr", "ibb", "fld_1")
                return {
                    "action": "irrigation_raw_activated",
                    "actor": "reviewer",
                    "audit_id": self.version,
                    "new_values": {
                        "raw_fraction": self.fraction,
                        "valid_until": (datetime.now(UTC) + timedelta(days=1)).isoformat(),
                        "evidence_sha256": "a" * 64,
                        "override_revision": self.revision(),
                    },
                }
            row = await super().fetchrow(sql, *args)
            if row is not None and self.stored_basis and "FROM water_ledger" in sql:
                return {**row, "taw_mm": 100.0, "raw_mm": 68.0}
            return row

    conn = CalibrationConn(depletion_mm=45.0)
    _patch(monkeypatch, conn, engine=_pm_et0_product(), stage=stage)
    records = []

    async def unavailable(*_args, **_kwargs):
        return None

    monkeypatch.setattr(mod, "get_field_waterlogging", unavailable)
    monkeypatch.setattr(mod, "resolve_canonical_spectral_state", unavailable)

    async def lineage(*_args):
        return SimpleNamespace(blocked=False, record_fields={}, report=lambda: {})

    monkeypatch.setattr(mod, "irrigation_candidate_lineage", lineage)

    async def submit(payload, tenant):
        records.append(payload["decision_value"])
        return {
            "decision_id": payload["decision_id"],
            "tenant_id": tenant,
            "authoritative": True,
            "persisted": True,
            "stage": "candidate",
        }

    async def snapshot(_lat, _lon):
        return {
            "t_min_c": 17.0,
            "t_max_c": 33.0,
            "wind_2m_ms": 2.0,
            "solar_rad_mj_m2": 22.0,
            "rh_mean_pct": 50.0,
            "rain_recent_mm": 0.0,
            "forecast_rain_mm": 0.0,
            "day_of_year": 191,
            "valid_time": "2026-07-10",
            "source": "weather-engine-forecast",
        }

    monkeypatch.setattr(mod, "_submit_candidate_to_decision", submit)
    monkeypatch.setattr(mod, "_field_weather_snapshot", snapshot)
    req = FieldIrrigationRequest(policy="water_saving", submit_to_decision=True)
    low = await field_irrigation_recommendation("fld_1", req, user=_TenantUser())
    assert low["recommendation"]["should_irrigate"] is True
    assert records[0]["provenance"]["raw_calibration"] == low["inputs"]["raw_calibration"]
    assert records[0]["provenance"]["raw_calibration"]["version"] == conn.version
    assert records[0]["provenance"]["raw_calibration"]["raw_fraction"] == 0.30

    conn.fraction, conn.version = 0.70, str(uuid4())
    conn.saved_at = datetime(2026, 7, 2, tzinfo=UTC)
    high = await field_irrigation_recommendation("fld_1", req, user=_TenantUser())
    assert high["recommendation"]["should_irrigate"] is False
    assert high["inputs"]["raw_calibration"]["version"] == conn.version
    assert high["inputs"]["taw_mm"] == low["inputs"]["taw_mm"]
    assert len(records) == 1

    conn.stored_basis = True
    stored = await field_irrigation_recommendation("fld_1", req, user=_TenantUser())
    assert stored["inputs"]["raw_fraction"] == 0.68
    assert "raw_calibration" not in stored["inputs"]
