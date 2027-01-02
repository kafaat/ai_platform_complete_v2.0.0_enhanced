"""«ما القياسات؟» gets the verified values, with unit and date, or the reason there are none."""

import copy
import hashlib
import json
import os
import subprocess
import sys
from datetime import UTC, datetime
from pathlib import Path
from unittest.mock import AsyncMock

import httpx
import pytest
from fastapi.testclient import TestClient

from services.ai_agronomist import ai_evidence_runtime as runtime
from services.ai_agronomist import main
from services.ai_agronomist.field_measurements import measurements_ar
from shared.ai.structured_advisory import (
    SCHEMA,
    AdvisoryRejected,
    fact_catalog,
    model_selection_context,
    preview_advisory,
)
from tests_v9.test_b6m4_structured_advisory import FIELD, TENANT, rehash, state

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
DAY = "2026-12-20"
INDICES = ("ndvi", "ndre", "ndmi", "msi")


def weather(**current):
    return {
        "schema_version": "wx10/canonical-weather-state/1.0.0",
        "quality_status": "validated",
        "limitations": [],
        "products": {
            "current": {
                "temperature_c": 24.2,
                "humidity_pct": 55,
                "wind_speed_ms": 2.4,
                "precipitation_mm": 0.0,
                "time": "2026-12-29T03:15",
                "observed_at": "2026-12-29T03:15",
                "valid_time": "2026-12-29T03:15:00+03:00",
                "location": {"lat": 15.0, "lon": 44.0},
                **current,
            }
        },
    }


def spectral(limitations=(), **values):
    values = values or {"ndvi": 0.61}
    return {
        "schema": "canonical_spectral_state.v1",
        "quality_status": "validated",
        "limitations": list(limitations),
        "indices": {ix: values.get(ix) for ix in INDICES},
        "acquisition_date": DAY,
        "index_provenance": {
            ix: {"value": v, "acquisition_date": DAY, "quality_status": "validated"}
            for ix, v in values.items()
        },
    }


def reading(value, unit, source="laboratory", at="2026-11-02T08:00:00Z", **more):
    return {
        "value": value,
        "unit": unit,
        "evidence_class": "measured",
        "selected_source": source,
        "observed_at": at,
        "verification_required": False,
        "confidence": 0.9,
        "uncertainty": {},
        **more,
    }


def soil(*layers, conflicts=()):
    return {
        "schema_version": "soil-profile.v1",
        "quality_status": "verified",
        "layers": [
            {"depth_from_cm": top, "depth_to_cm": bottom, "properties": properties}
            for top, bottom, properties in layers
        ],
        "conflicts": list(conflicts),
        "model_inputs": {"field_capacity": 0.31},
    }


def owner_state(**products):
    current = state()
    for name in ("weather", "water", "soil", "spectral"):
        current[name] = products.get(name)
    current["availability"] = {
        key: current[key] is not None for key in ("weather", "soil", "water", "spectral")
    }
    current["ai_context_pack"] = {"field_id": FIELD, "tenant_id": TENANT}
    return rehash(current)


NOW = datetime(2026, 12, 28, 22, tzinfo=UTC)
LIVE = "2026-12-28T21:00:00Z"  # an hour before NOW


def text(day=None, now=NOW, **products):
    return measurements_ar(owner_state(**products), field_id=FIELD, day=day, now=now)


def ask(monkeypatch, current, body=None, headers=None, receipt=None, found=()):
    """The whole chat path; only the wire to other services is canned."""

    def transport(request):
        if request.url.path == "/v1/search":
            return httpx.Response(200, json={"annotations": list(found)})
        if request.url.path == "/v1/edges":
            return httpx.Response(200, json={"edges": []})
        raise AssertionError(request.url.path)

    client = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: client(transport=httpx.MockTransport(transport), **kw)
    )
    monkeypatch.setenv("AI_GENERATION_ENABLED", "false")
    audit = AsyncMock(
        return_value=receipt
        if receipt is not None
        else {
            "status": "recorded",
            "persisted": True,
            "receipt_id": "bc37779f-a57f-4ae1-a811-26912a4b639b",
        }
    )
    monkeypatch.setattr(runtime, "_record_ai_advice_event", audit)
    monkeypatch.setattr(runtime, "_fetch_canonical_field_state", AsyncMock(return_value=current))
    answer = TestClient(main.app).post(
        "/v1/chat",
        json={"field_id": FIELD, "question": "ما آخر قياسات الحقل؟", **(body or {})},
        headers={"X-Tenant-Id": TENANT, **(headers or {})},
    )
    assert answer.status_code == 200, answer.text
    return answer.json(), audit


def imagery(current, day=DAY):
    current["ai_context_pack"] = {
        "field_id": FIELD,
        "tenant_id": TENANT,
        "readiness": {"complete": True},
        "imagery_timeline": {
            "available": True,
            "per_indicator": {"ndvi": {"available": True, "dates": [day]}},
        },
    }
    return current


def _at_fixture_time(monkeypatch):
    from services.ai_agronomist import field_answer

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime(2026, 12, 29, 0, 30, tzinfo=UTC)

    monkeypatch.setattr(field_answer, "datetime", Clock)


def test_the_answer_carries_the_verified_values_and_the_receipt_covers_them(monkeypatch):
    _at_fixture_time(monkeypatch)
    body, audit = ask(monkeypatch, owner_state(weather=weather(), spectral=spectral()))
    shown = body["answer_ar"]
    assert "الحرارة 24.2 °م" in shown and "الرطوبة النسبية 55 %" in shown
    assert "2026-12-29 00:15 UTC" in shown  # the instant, not the provider's wall clock
    assert "NDVI 0.61" in shown and DAY in shown
    assert audit.await_args.kwargs["answer_digest"] == hashlib.sha256(shown.encode()).hexdigest()
    assert body["message"] == shown
    # A list of readings is no advice.
    assert body["generation_surfaced"] is False
    assert body["advisory"]["decision"] == "advisory_only"
    assert body["advisory"]["requires_human_review"] is True


def test_a_chosen_day_shows_that_days_index_and_nothing_of_today(monkeypatch):
    current = imagery(owner_state(weather=weather(), spectral=spectral()))
    body, _ = ask(monkeypatch, current, {"selected_imagery_date": DAY})
    assert "NDVI 0.61" in body["answer_ar"]
    assert "الحرارة" not in body["answer_ar"]
    assert body["selected_imagery_measurements_available"] is True


def test_a_scene_whose_index_is_of_another_day_shows_no_value(monkeypatch):
    current = imagery(owner_state(weather=weather(), spectral=spectral()), day="2026-12-10")
    body, _ = ask(monkeypatch, current, {"selected_imagery_date": "2026-12-10"})
    assert "0.61" not in body["answer_ar"] and "24.2" not in body["answer_ar"]
    assert "لا يتوفر مؤشر مؤهّل بهذا التاريخ" in body["answer_ar"]
    assert body["selected_imagery_measurements_available"] is False


def test_an_unproved_scene_day_shows_no_value(monkeypatch):
    current = imagery(owner_state(spectral=spectral()), day="2026-12-10")
    body, _ = ask(monkeypatch, current, {"selected_imagery_date": DAY})
    assert body["selected_imagery_scene_verified"] is False
    assert "0.61" not in body["answer_ar"]


def test_a_recommendation_lists_no_readings(monkeypatch):
    current = owner_state(weather=weather())
    monkeypatch.setattr(runtime, "_record_ai_advice_event", AsyncMock(return_value={}))
    ask(monkeypatch, current)  # the same wire
    answer = TestClient(main.app).post(
        "/v1/recommend",
        json={"field_id": FIELD, "question": "ما القياسات؟"},
        headers={"X-Tenant-Id": TENANT},
    )
    assert answer.status_code == 200
    assert "24.2" not in answer.json()["answer_ar"]


def test_a_product_its_owner_limits_is_named_without_its_numbers():
    shown = text(
        weather=weather(),
        spectral=spectral(["spectral_quality_not_eligible_for_confirmation"], ndvi=0.61, ndmi=0.2),
        water={
            "schema_version": "canonical_water_state.v1",
            "quality_status": "validated",
            "limitations": ["surface runoff not modelled"],
            "depletion_mm": 37.5,
        },
    )
    assert "0.61" not in shown and "37.5" not in shown
    assert "مؤشرات الصور" in shown and "الميزان المائي" in shown
    assert "غير متوفر: التربة." in shown


STRESS_ONLY = [
    "ndmi_msi_temporal_compatibility_not_verified",
    "spectral_water_confirmation_unavailable",
]
NO_PROOF = "لتأكيد إجهاد مائي أو نفيه"


def _image(limitations):
    """An image with a loud stress reading its owner does not confirm."""
    stress = {"confirmation_available": False, "signal": "severe", "independent_evidence_count": 2}
    image = spectral(ndvi=0.61, ndmi=-0.2, msi=1.9)
    return {**image, "water_stress": stress, "limitations": limitations}


@pytest.mark.parametrize("limits", [STRESS_ONLY, STRESS_ONLY[:1], STRESS_ONLY[1:]])
def test_an_unconfirmed_water_stress_withholds_that_conclusion_alone(monkeypatch, limits):
    """ADR-0069, the owner's decision of 2026-12-31."""
    _at_fixture_time(monkeypatch)
    current = owner_state(spectral=_image(limits))
    paths = fact_catalog(current, field_id=FIELD)
    assert {f"/spectral/indices/{ix}" for ix in ("ndvi", "ndmi", "msi")} <= set(paths)
    assert not [path for path in paths if "water_stress" in path]
    for question, value in {
        "كم NDVI؟": "NDVI 0.61",
        "هل مؤشر MSI يدل على إجهاد مائي؟": "MSI 1.9",
        "ما قياسات الحقل؟": "NDMI -0.2 (تاريخ الالتقاط 2026-12-20)",
    }.items():
        with monkeypatch.context() as wire:
            told = ask(wire, current, {"question": question})[0]["answer_ar"]
        assert value in told and NO_PROOF in told and "severe" not in told


@pytest.mark.parametrize("question", ["هل يحتاج الحقل ري اليوم؟", "هل الحقل يعاني من إجهاد مائي؟"])
def test_an_unconfirmed_image_decides_no_question_about_water(monkeypatch, question):
    _at_fixture_time(monkeypatch)
    told = ask(monkeypatch, owner_state(spectral=_image(STRESS_ONLY)), {"question": question})[0]
    assert "1.9" not in told["answer_ar"] and "-0.2" not in told["answer_ar"]


@pytest.mark.parametrize(
    "limits",
    [
        [*STRESS_ONLY, "spectral_quality_not_eligible_for_confirmation"],
        [*STRESS_ONLY, "stale_product"],
        [*STRESS_ONLY, "a limit this advisor has never heard of"],
        [STRESS_ONLY],
        STRESS_ONLY[0],
        {STRESS_ONLY[0]: True},
    ],
)
def test_any_other_limit_withholds_the_whole_image(monkeypatch, limits):
    _at_fixture_time(monkeypatch)
    current = owner_state(spectral=_image(limits))
    assert not [p for p in fact_catalog(current, field_id=FIELD) if p.startswith("/spectral/")]
    for question in ("كم NDVI؟", "ما قياسات الحقل؟"):
        with monkeypatch.context() as wire:
            assert "0.61" not in ask(wire, current, {"question": question})[0]["answer_ar"]


@pytest.mark.parametrize(
    "record",
    [
        {"stale": True},
        {"conflict": True},
        {"operational_eligible": False},
        {"limitations": ["a limit of this index alone"]},
        {"real_data": False},
        {"estimated": True},
        {"quality_status": "unknown"},
        {"acquisition_date": "2027-11-01"},
        {"acquisition_date": None},
    ],
)
def test_an_index_its_own_record_does_not_support_is_not_told(monkeypatch, record):
    _at_fixture_time(monkeypatch)
    image = _image(STRESS_ONLY)
    image["index_provenance"]["msi"].update(record)
    current = owner_state(spectral=image)
    for question in ("كم MSI في الحقل؟", "هل مؤشر MSI يدل على إجهاد مائي؟", "ما قياسات الحقل؟"):
        with monkeypatch.context() as wire:
            assert "1.9" not in ask(wire, current, {"question": question})[0]["answer_ar"]


async def test_no_generated_or_spoken_answer_publishes_an_image_that_confirms_no_stress():
    """It would print a path and a number, without the day or the sentence (ADR-0069)."""
    rain = {"schema_version": "canonical_weather_state.v1", "quality_status": "validated"}
    current = owner_state(spectral=_image(STRESS_ONLY), weather={**rain, "rain_mm": 4.0})
    offered = model_selection_context(
        tenant_id=TENANT, field_id=FIELD, state=current, candidates=[]
    )
    assert [claim["path"] for claim in offered["available_claims"]] == ["/weather/rain_mm"]
    claim = fact_catalog(current, field_id=FIELD)["/spectral/indices/msi"]
    written = {
        "schema_version": SCHEMA,
        "field_id": FIELD,
        "evidence_fingerprint": offered["evidence_fingerprint"],
        "claims": [claim],
        "candidate_ids": [],
    }
    with pytest.raises(AdvisoryRejected, match="unsupported_claim"):
        await preview_advisory(
            json.dumps(written), tenant_id=TENANT, field_id=FIELD, state=current, candidates=[]
        )
    confirmed = owner_state(spectral=_image([]))
    offered = model_selection_context(
        tenant_id=TENANT, field_id=FIELD, state=confirmed, candidates=[]
    )
    assert "/spectral/indices/msi" in [claim["path"] for claim in offered["available_claims"]]


def test_the_two_names_free_no_other_product():
    water = {"schema_version": "canonical_water_state.v1", "quality_status": "validated"}
    current = owner_state(water={**water, "limitations": STRESS_ONLY, "depletion_mm": 37.5})
    assert not fact_catalog(current, field_id=FIELD)


def test_a_confirmed_image_is_told_without_the_sentence(monkeypatch):
    _at_fixture_time(monkeypatch)
    current = owner_state(spectral=_image([]))
    # A confirmed image still supplies NDVI. Its evidence count is metadata.
    assert "/spectral/water_stress/independent_evidence_count" not in fact_catalog(
        current, field_id=FIELD
    )
    for question in ("كم NDVI؟", "ما قياسات الحقل؟"):
        with monkeypatch.context() as wire:
            told = ask(wire, current, {"question": question})[0]["answer_ar"]
        assert "0.61" in told and NO_PROOF not in told


def test_the_voice_a_callers_own_state_and_no_field_get_no_readings(monkeypatch):
    """Only the owner's snapshot is shown, and only where the answer is read."""
    _at_fixture_time(monkeypatch)
    current = owner_state(weather=weather())
    with monkeypatch.context() as first:
        body, _ = ask(first, current)
    assert "24.2" in body["answer_ar"]
    said = json.loads(json.dumps(current))
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "t" * 40)
    # Whether a voice request is allowed at all is asked in test_realtime_voice_ai.py.
    monkeypatch.setattr(runtime, "_require_voice_policy", lambda *_: None)
    for more, headers in (
        ({"voice_read_only": True}, {}),
        ({"current_field_state": said}, {"X-Agent-Token": "t" * 40}),
        ({"field_id": None}, {}),
    ):
        with monkeypatch.context() as again:
            body, _ = ask(again, current, more, headers)
        assert "24.2" not in body["answer_ar"], more
        assert "موثّق" not in body["answer_ar"], more
        assert "قياسات الحقل" not in body["answer_ar"], more


@pytest.mark.parametrize("quality", ["degraded", "estimated", None])
def test_an_unvalidated_product_shows_no_number(quality):
    product = weather()
    product["quality_status"] = quality
    assert "24.2" not in text(weather=product)


def test_nothing_at_all_is_said_as_such():
    assert (
        text()
        == " لا يتوفر للحقل قياس موثّق. غير متوفر: الطقس، الميزان المائي، التربة، مؤشرات الصور."
    )


@pytest.mark.parametrize("change", ["value", "digest", "field"])
def test_an_altered_snapshot_shows_no_number(change):
    current = owner_state(weather=weather())
    if change == "value":
        current["weather"]["products"]["current"]["temperature_c"] = 41
    elif change == "digest":
        current["state_digest"] = "0" * 64
    else:
        current["field_id"] = "another"
    shown = measurements_ar(current, field_id=FIELD)
    assert shown == " تعذّر التحقّق من سلامة قياسات الحقل، فلم تُعرض."


@pytest.mark.parametrize(
    "gone",
    [
        {"valid_time": None},  # wall clock of an unnamed zone
        {"valid_time": "yesterday"},
        {"valid_time": "2026-12-29T03:15"},
    ],
)
def test_weather_without_an_instant_is_withheld(gone):
    shown = text(weather=weather(**gone))
    assert "24.2" not in shown and "الطقس" in shown


def test_an_aware_observation_time_is_enough():
    shown = text(
        now=datetime(2026, 12, 29, 0, 30, tzinfo=UTC),
        weather=weather(valid_time=None, observed_at="2026-12-29T00:27:20.45+00:00"),
    )
    assert "2026-12-29 00:27 UTC" in shown and "24.2" in shown


@pytest.mark.parametrize("bad", [None, True, "24.2", float("inf")])
def test_only_a_finite_number_is_a_reading(bad):
    shown = text(weather=weather(temperature_c=bad, valid_time=LIVE))
    assert "الحرارة 24" not in shown and "الرطوبة النسبية 55 %" in shown
    assert "لا قيمة صالحة من الطقس لـ: الحرارة." in shown


def test_an_index_without_its_own_day_is_withheld():
    product = spectral(ndvi=0.61, ndre=0.33)
    del product["index_provenance"]["ndre"]["acquisition_date"]
    shown = text(spectral=product)
    assert "NDVI 0.61" in shown and "0.33" not in shown
    assert "مؤشرات بلا تاريخ التقاط لم تُعرض: NDRE." in shown


def test_soil_readings_carry_depth_day_and_source():
    shown = text(
        soil=soil(
            (30, 60, {"ec": reading(6.4, "dS/m")}),
            (0, 30, {"soil_moisture": reading(22.5, "vwc_pct", "sensor", LIVE)}),
        )
    )
    assert "رطوبة التربة 22.5 % حجميًا (عمق 0–30 سم، 2026-12-28 21:00 UTC، حسّاس)" in shown
    assert (
        "ملوحة مستخلص العجينة المشبعة ECe 6.4 dS/m (عمق 30–60 سم، 2026-11-02 08:00 UTC، مختبر)"
        in shown
    )
    assert shown.index("22.5") < shown.index("6.4")


@pytest.mark.parametrize(
    "change",
    [
        {"evidence_class": "modelled", "selected_source": "soilgrids"},
        {"evidence_class": "modelled"},
        {"verification_required": True},
        {"verification_required": None},
        {"observed_at": None},
        {"observed_at": "2026-11-02T08:00:00"},
        {"unit": None},
        {"unit": "furlong"},
        {"selected_source": "smartphone"},
        {"value": "6.4"},
        {"value": True},
        {"value": float("inf")},
        {"value": float("nan")},
        {"value": 10**400},
        {"uncertainty": "unknown"},
        {"alternatives": "6.4"},
    ],
)
def test_a_soil_value_that_is_not_a_proved_reading_is_withheld(change):
    shown = text(soil=soil((0, 30, {"ec": {**reading(6.4, "dS/m"), **change}})))
    assert "6.4" not in shown and "لا يتوفر للحقل قياس موثّق" in shown
    assert "التربة: قراءات تربة لم تُعرض لأن جودتها لم تُقبل" in shown and "عددها 1." in shown


def test_one_broken_reading_does_not_hide_the_good_one():
    item = {"ec": reading(6.4, "dS/m"), "bulk_ec": "a sentence"}
    shown = text(soil=soil((0, 30, item)))
    assert "ECe 6.4 dS/m" in shown and "عددها 1." in shown


@pytest.mark.parametrize(
    "name, unit",
    [("soil_moisture", "vwc_pct"), ("soil_temperature", "degC"), ("pore_water_ec", "dS/m")],
)
@pytest.mark.parametrize(
    "at, told",
    [
        (LIVE, True),
        ("2026-12-28T18:00:01Z", True),
        ("2026-12-28T17:59:00Z", False),
        ("2026-12-08T21:00:00Z", False),
    ],
)
def test_a_reading_of_what_changes_within_hours_is_not_shown_when_it_is_old(name, unit, at, told):
    """The stored profile was accepted when it was composed; a dead sensor's last word ages in it."""
    shown = text(soil=soil((0, 30, {name: reading(22.5, unit, "sensor", at)})))
    assert ("22.5" in shown) is told
    assert ("مضى عليها أكثر من 4 ساعات فلم تُعرض، عددها 1." in shown) is not told
    # What a laboratory measured in the ground stands for longer.
    assert "ECe 6.4" in text(soil=soil((0, 30, {"ec": reading(6.4, "dS/m")})))


@pytest.mark.parametrize(
    "name, unit, source, words",
    [
        ("soil_moisture", "available_pct", "sensor", "رطوبة التربة 22.5 % من الماء المتاح ("),
        ("soil_moisture", "m3/m3", "sensor", "رطوبة التربة 0.225 م³/م³ ("),
        ("soil_temperature", "degC", "sensor", "حرارة التربة 22.5 °م ("),
        ("bulk_ec", "dS/m", "sensor", "الظاهري للتربة (ليس ECe) 22.5 dS/m ("),
        ("pore_water_ec", "dS/m", "sensor", "توصيل ماء المسام (ليس ECe) 22.5 dS/m ("),
        ("ec", "dS/m", "field", "لم يُقس في مختبر (ليس ECe) 22.5 dS/m ("),
        ("ec", "dS/m", "sensor", "لم يُقس في مختبر (ليس ECe) 22.5 dS/m ("),
    ],
)
def test_each_soil_reading_has_its_own_name_and_unit(name, unit, source, words):
    value = 0.225 if unit == "m3/m3" else 22.5
    shown = text(soil=soil((0, 30, {name: reading(value, unit, source, LIVE)})))
    assert words in shown
    assert {"sensor": "حسّاس)", "field": "قياس حقلي)"}[source] in shown
    assert "المشبعة ECe" not in shown


def test_a_higher_laboratory_salinity_of_the_same_depth_is_told():
    """The latest sample is selected; another zone's may be the one that harms the crop."""

    def other(value, accepted=True, source="laboratory", at="2026-10-05T00:00:00Z", unit="dS/m"):
        return {
            "value": value,
            "accepted": accepted,
            "confidence": 0.9,
            "source_type": source,
            "observed_at": at,
            "unit": unit,
        }

    def told(*others):
        layer = (0, 30, {"ec": reading(1.2, "dS/m", alternatives=[other(1.2), *others])})
        conflict = {"property": "ec", "depth_from_cm": 0, "depth_to_cm": 30}
        return text(soil=soil(layer, conflicts=[conflict]))

    assert "وأعلى نتيجة مختبر مقبولة لهذا العمق 17 dS/m بتاريخ 2026-10-05" in told(
        other(6), other(17), other(3)
    )
    for no in (
        other(17, accepted=False),
        other(17, source="field"),
        other(17, at=None),
        other(17, unit="mS/cm"),
        other(0.4),
    ):
        shown = told(no)
        assert "أعلى نتيجة" not in shown and "توجد قراءة أخرى مختلفة" in shown


def test_a_reading_of_a_time_to_come_is_held_and_not_called_old():
    item = reading(22.5, "vwc_pct", "sensor", "2026-12-28T22:30:00Z")
    shown = text(soil=soil((0, 30, {"soil_moisture": item})))
    assert "22.5" not in shown and "مضى عليها" not in shown and "عددها 1." in shown


def test_a_depth_without_an_end_is_held():
    shown = text(soil=soil((0, float("inf"), {"ec": reading(6.4, "dS/m")})))
    assert "6.4" not in shown and "inf" not in shown


def test_a_sensors_midnight_keeps_its_hour():
    item = reading(22.5, "vwc_pct", "sensor", "2026-12-29T00:00:00Z")
    shown = text(
        now=datetime(2026, 12, 29, 1, tzinfo=UTC), soil=soil((0, 30, {"soil_moisture": item}))
    )
    assert "2026-12-29 00:00 UTC" in shown


def test_a_sample_known_by_its_day_has_no_hour():
    item = reading(6.4, "dS/m", at="2026-11-02T00:00:00+00:00")
    shown = text(soil=soil((0, 30, {"ec": item})))
    assert "سم، 2026-11-02، مختبر)" in shown and "00:00" not in shown


def test_a_soil_test_without_a_shown_property_gives_its_own_reason():
    shown = text(soil=soil((0, 30, {"ph": reading(7.9, "pH")})))
    assert shown.startswith(" لا يتوفر للحقل قياس موثّق. التربة: خصائص تربة لا يثبت الملف قبول")
    assert "الحموضة" in shown and "7.9" not in shown and "قيّد استعمالها" not in shown


def test_a_property_the_profile_does_not_vouch_for_is_named_without_its_value():
    """One accepted reading passes the gate of the whole profile; pH carries no mark of its own."""
    shown = text(
        soil=soil(
            (0, 30, {"ec": reading(2.1, "dS/m"), "ph": reading(7.9, "pH"), "x": reading(1, "u")})
        )
    )
    assert "ECe 2.1" in shown and "7.9" not in shown
    assert "خصائص تربة لا يثبت الملف قبول جودتها، فلم تُعرض: الحموضة، خصائص أخرى." in shown


def test_a_moisture_percentage_without_a_basis_says_so():
    shown = text(soil=soil((0, 30, {"soil_moisture": reading(22.5, "%", "sensor", LIVE)})))
    assert "22.5 % (أساس النسبة غير معلن)" in shown


def test_a_standing_disagreement_and_an_assumed_depth_are_told():
    layer = (0, 30, {"soil_moisture": reading(22.5, "vwc_pct", "sensor", LIVE)})
    layer[2]["soil_moisture"]["uncertainty"] = {"depth_declared": False}
    conflict = {"property": "soil_moisture", "depth_from_cm": 0, "depth_to_cm": 30}
    told = "توجد قراءة أخرى مختلفة"
    assert told in text(soil=soil(layer, conflicts=[{**conflict, "simultaneous": True}]))
    # Moisture that only changed since an earlier reading is no disagreement.
    assert told not in text(soil=soil(layer, conflicts=[{**conflict, "simultaneous": False}]))
    assert told not in text(soil=soil(layer, conflicts=[{**conflict, "depth_from_cm": 30}]))
    assert "عمق 0–30 سم مفترض" in text(soil=soil(layer))


def test_many_soil_readings_are_cut_with_a_count():
    layers = [
        (d, d + 1, {"soil_temperature": reading(d + 0.5, "degC", "sensor", LIVE)})
        for d in range(15)
    ]
    shown = text(soil=soil(*layers))
    assert shown.count("حرارة التربة") == 12
    assert "لم تُعرض لكثرتها، عددها 3." in shown


def test_the_same_snapshot_gives_the_same_words_and_is_not_changed():
    current = owner_state(
        weather=weather(), spectral=spectral(), soil=soil((0, 30, {"ec": reading(2, "dS/m")}))
    )
    before = copy.deepcopy(current)
    first = measurements_ar(current, field_id=FIELD, now=NOW)
    assert first == measurements_ar(copy.deepcopy(current), field_id=FIELD, now=NOW)
    assert current == before


@pytest.mark.parametrize(
    "value, words",
    [
        (0.7312345, "0.7312"),
        (0.0, "0"),
        (1010.3, "1010.3"),
        (0.00002, "0.00002"),
        (1e308, "1e+308"),
        (5e-324, "4.94e-324"),
    ],
)
def test_a_number_is_the_owners_to_four_decimals_and_never_a_false_zero(value, words):
    assert f"في اليوم كله {words} مم" in text(
        weather=weather(precipitation_mm=value, valid_time=LIVE)
    )


_OWNERS = r"""
import asyncio, json, sys
from datetime import UTC, datetime, timedelta
root, tenant, field = sys.argv[1:4]
for part in ("sahool-platform", "weather-service", "soil-service"):
    sys.path.insert(0, f"{root}/services/{part}")
sys.path.insert(0, root)
import httpx
import open_meteo
from canonical_weather_state import build_canonical_weather_state, current_view
from profile_composer import compose_snapshot
from api import canonical_soil_state, raster_service_client, weather_service_client
from api.canonical_spectral_state import resolve_canonical_spectral_state
from core.canonical_field_state import compose_canonical_field_state

NOW = datetime(2026, 12, 29, 0, 30, tzinfo=UTC)
payload = {
    "utc_offset_seconds": 10800, "timezone": "Asia/Aden",
    "current": {
        "time": "2026-12-29T03:15", "temperature_2m": 24.2, "relative_humidity_2m": 55,
        "wind_speed_10m": 9.0, "precipitation": 0.0, "cloud_cover": 15,
        "surface_pressure": 1010.3, "wind_direction_10m": 280, "wind_gusts_10m": 16.2,
        "weather_code": 1, "is_day": 1,
    },
}
async def provider(*a, **k):
    return payload
open_meteo._fetch_json = provider

def row(prop, value, source, unit=None, at=NOW, quality="accepted", top=0, bottom=30):
    return {
        "observation_id": f"{prop}-{top}", "property": prop, "value_json": value, "unit": unit,
        "depth_from_cm": top, "depth_to_cm": bottom, "observed_at": at, "received_at": at,
        "source_type": source, "source_id": "s", "quality_status": quality, "confidence": 0.8,
    }
snapshot = compose_snapshot(tenant_id=tenant, field_id=field, now=NOW, observations=[
    row("soil_moisture", 22.5, "sensor", "vwc_pct"),
    row("ec", 6.4, "laboratory", "dS/m", NOW - timedelta(days=30), top=30, bottom=60),
    *([
        row("ec", 3.2, "laboratory", "dS/m", NOW - timedelta(days=15)) | {"observation_id": "ec-old", "source_id": "old"},
        row("ec", 4.1, "laboratory", "dS/m", NOW - timedelta(days=2)) | {"observation_id": "ec-new", "source_id": "new"},
    ] if "history" in sys.argv[4:] else []),
    row("ph", 7.9, "laboratory", "pH"),
    row("field_capacity", 0.31, "laboratory"), row("wilting_point", 0.14, "laboratory"),
    row("rootable_depth", 60, "field"),
]).model_dump(mode="json")

async def go():
    real = httpx.AsyncClient
    seen = await open_meteo.fetch_current(15.0, 44.0)
    view = current_view(build_canonical_weather_state(
        lat_deg=15.0, valid_time=seen.get("time"), current_observation=seen))
    async def current(*a, **k):
        return json.loads(json.dumps(view))
    weather_service_client.weather_get_json = current
    weather = await weather_service_client.get_canonical_field_weather(15.0, 44.0)
    canonical_soil_state.httpx.AsyncClient = lambda **kw: real(
        transport=httpx.MockTransport(lambda r: httpx.Response(200, json=snapshot)))
    soil = await canonical_soil_state.resolve_canonical_soil_state(tenant_id=tenant, field_id=field)
    async def grid(*a, **k):
        with open(f"{root}/tests_v9/fixtures/raster_indicator_grid_reply.json", encoding="utf-8") as f:
            reply = json.load(f)
        # Keep the owner's nested product and provenance aligned with this synthetic scene.
        when = "2026-12-20T08:30:00Z"
        stats = {"min": 0.61, "max": 0.61, "mean": 0.61}
        product = reply["indicator_product"]
        for layer in (reply, product):
            layer.update(field_id=field, index=k["index"], date=when, stats=stats, valid_pixel_ratio=0.75)
        product["provenance"].update(capture_datetime=when, acquisition_datetime=when,
                                     valid_pixel_pct=75.0, source_uri=f"file:///data/{k['index']}.tif")
        reply["grid"] = [[0.61, None], [0.61, 0.61]]
        reply["grid_stats"] = stats
        reply["zones"][0]["mean"] = 0.61
        return reply
    raster_service_client.get_indicator_grid = grid
    spectral = await resolve_canonical_spectral_state(tenant_id=tenant, field_id=field)
    return compose_canonical_field_state(field_id=field, season_id=None, as_of_time=NOW.isoformat(),
        weather=weather, soil=soil, spectral=spectral).to_dict()
print("STATE" + json.dumps(asyncio.run(go()), default=str))
"""


def test_what_the_owners_really_publish_reaches_the_answer(monkeypatch):
    """The services' own code makes the snapshot; the names and shapes above are not enough."""
    _at_fixture_time(monkeypatch)
    ran = subprocess.run(  # its own process: the services share module names
        [sys.executable, "-c", _OWNERS, str(ROOT), TENANT, FIELD, "history"],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        env={**os.environ, "INTERNAL_SERVICE_TOKEN": "t" * 40, "PYTHONIOENCODING": "utf-8"},
        check=False,
    )
    assert ran.returncode == 0, ran.stderr[-3000:]
    current = json.loads(ran.stdout.split("STATE", 1)[1])
    current["ai_context_pack"] = {"field_id": FIELD, "tenant_id": TENANT}
    with monkeypatch.context() as wire:
        body, _ = ask(wire, current)
    shown = body["answer_ar"]
    assert "(2026-12-29 00:15 UTC): الحرارة 24.2 °م، الرطوبة النسبية 55 %" in shown
    assert "سرعة الريح 2.5 م/ث، الهطول في آخر فترة رصد قصيرة" in shown
    assert "رطوبة التربة 22.5 % حجميًا (عمق 0–30 سم" in shown
    assert "ECe 6.4 dS/m (عمق 30–60 سم" in shown
    assert "ECe 4.1 dS/m (عمق 0–30 سم" in shown
    assert any(c["property"] == "ec" for c in current["soil"]["conflicts"])
    with monkeypatch.context() as wire:
        latest, _ = ask(wire, current, {"question": "ما ملوحة السطح؟"})
    assert "ECe 4.1 dS/m" in latest["answer_ar"] and "3.2" not in latest["answer_ar"]
    assert "الحموضة" in shown and "7.9" not in shown
    # ADVISOR-IMAGE-INDEX-NEVER-QUALIFIES-01: the owner never declares NDMI and MSI comparable.
    # That withholds the conclusion about water stress, and not the index (ADR-0069).
    assert set(current["spectral"]["limitations"]) <= set(STRESS_ONLY)
    assert "0.61" in shown and NO_PROOF in shown


def test_the_owners_surface_salinity_answers_the_question_about_it(monkeypatch):
    """Its owner writes the chosen sample's instant with «Z» and the alternatives' with «+00:00»."""
    _at_fixture_time(monkeypatch)
    sample = 'row("ec", 6.4, "laboratory", "dS/m", NOW - timedelta(days=30), top=30, bottom=60)'
    assert sample in _OWNERS
    ran = subprocess.run(
        [
            sys.executable,
            "-c",
            _OWNERS.replace(sample, 'row("ec", 3.1, "laboratory", "dS/m", NOW)'),
            str(ROOT),
            TENANT,
            FIELD,
        ],
        capture_output=True,
        text=True,
        encoding="utf-8",
        timeout=120,
        env={**os.environ, "INTERNAL_SERVICE_TOKEN": "t" * 40, "PYTHONIOENCODING": "utf-8"},
        check=False,
    )
    assert ran.returncode == 0, ran.stderr[-3000:]
    current = json.loads(ran.stdout.split("STATE", 1)[1])
    current["ai_context_pack"] = {"field_id": FIELD, "tenant_id": TENANT}
    body, _ = ask(monkeypatch, current, {"question": "كم ملوحة التربة"})
    assert "ECe 3.1 dS/m (عمق 0–30 سم" in body["answer_ar"]


@pytest.mark.parametrize("question", ["كم NDVI؟", "ما قياسات الحقل؟"])
@pytest.mark.parametrize(
    "day,old", [("2026-12-15", False), ("2026-12-14", True), ("2021-11-10", True)]
)
def test_scene_freshness_warning_reaches_chat_and_its_receipt(monkeypatch, question, day, old):
    _at_fixture_time(monkeypatch)
    product = spectral()
    product["index_provenance"]["ndvi"]["acquisition_date"] = day
    current = owner_state(spectral=product)
    body, audit = ask(monkeypatch, current, {"question": question})
    shown = body["answer_ar"]
    assert "NDVI 0.61" in shown and day in shown
    assert ("الصورة قديمة" in shown) is old
    assert audit.await_args.kwargs["answer_digest"] == hashlib.sha256(shown.encode()).hexdigest()


def test_old_scene_warning_follows_only_the_indices_actually_shown():
    image = spectral(ndvi=0.61, ndre=0.33)
    old = "2021-11-10"
    image["index_provenance"]["ndre"]["acquisition_date"] = old
    current = owner_state(spectral=image)

    def show(**kwargs):
        return measurements_ar(current, field_id=FIELD, now=NOW, **kwargs)

    all_readings = show()
    assert "NDVI 0.61" in all_readings
    assert "الصورة قديمة" not in all_readings.split("NDRE")[0]
    assert "الصورة قديمة" in all_readings.split("NDRE")[1]
    recent = show(day=DAY, scene_indices=INDICES)
    assert "NDRE" not in recent and "الصورة قديمة" not in recent
    history = show(day=old, scene_indices=INDICES)
    assert "NDVI" not in history and "NDRE 0.33" in history and "الصورة قديمة" in history
    assert "الصورة قديمة" not in show(permitted=set())


@pytest.mark.parametrize("selected", [False, True])
def test_inventory_does_not_publish_future_index(selected):
    image = spectral(ndvi=0.61, ndre=0.42)
    future = "2026-12-29"
    image["index_provenance"]["ndvi"]["acquisition_date"] = future
    shown = measurements_ar(
        owner_state(spectral=image),
        field_id=FIELD,
        now=NOW,
        day=future if selected else None,
        scene_indices=INDICES,
    )
    assert "0.61" not in shown
    if not selected:
        assert "0.42" in shown


@pytest.mark.parametrize("stamp", ["2026-12-29T01:00:01+03:00", "bad"])
def test_inventory_rejects_future_or_corrupt_primary_weather_instant(stamp):
    shown = text(weather=weather(valid_time=stamp, observed_at=LIVE), spectral=spectral())
    assert "24.2" not in shown and "NDVI 0.61" in shown


@pytest.mark.parametrize("with_image", [True, False])
def test_inventory_credits_only_products_actually_displayed(with_image):
    from services.ai_agronomist.field_answer import field_answer

    rejected = reading(23.45, "vwc_pct", "sensor", LIVE, quality_status="invalid")
    products = {"soil": soil((0, 30, {"soil_moisture": rejected}))}
    if with_image:
        products["spectral"] = spectral()
    answer = field_answer(
        "measurements",
        "measurement_value_unverified",
        state=owner_state(**products),
        field_id=FIELD,
        tenant_id=TENANT,
        day=None,
        scene_indices=(),
        evidence_ids=(),
        harvest=None,
        now=NOW,
    )
    assert "23.45" not in answer.text
    assert answer.sources == (("spectral",) if with_image else ())
    assert answer.gap == (None if with_image else "measurement_missing")


@pytest.mark.parametrize(
    "value,quality,show,critical",
    [
        (2.8, "invalid", True, False),
        (3.8, "invalid", False, False),
        (3.8, "verified", False, False),
        (9.75, "invalid", False, True),
    ],
)
def test_directed_ec_filters_rejected_alternatives_after_critical_review(
    value, quality, show, critical
):
    from services.ai_agronomist.field_answer import field_answer

    first = {
        "source_id": "a",
        "source_type": "laboratory",
        "observed_at": LIVE,
        "value": 3.25,
        "unit": "dS/m",
        "accepted": True,
        "confidence": 0.95,
    }
    second = {**first, "source_id": "b", "quality_status": quality, "value": value}
    ec = reading(3.25, "dS/m", "laboratory", LIVE, alternatives=[first, second])
    answer = field_answer(
        "كم ملوحة التربة؟",
        "surface_sample_verification_required",
        state=owner_state(soil=soil((0, 30, {"ec": ec}))),
        field_id=FIELD,
        tenant_id=TENANT,
        day=None,
        scene_indices=(),
        evidence_ids=(),
        harvest=None,
        now=NOW,
    )
    assert ("3.25" in answer.text) == show
    assert ("حرجة" in answer.text) == critical
    assert str(value) not in answer.text
    assert ("أعلى لم يُحسم" in answer.text) == (value == 3.8 and quality == "invalid")
    assert bool(answer.sources) == show


@pytest.mark.parametrize(
    "veto", [{"accepted": False}, {"verification_required": True}, {"evidence_class": "estimated"}]
)
def test_owner_veto_survives_chat_publication(monkeypatch, veto):
    _at_fixture_time(monkeypatch)
    image = spectral(ndvi=0.61, ndmi=0.32)
    image["index_provenance"]["ndvi"].update(veto)
    profile = soil((0, 30, {"soil_moisture": reading(23.45, "vwc_pct", "sensor", LIVE)}))
    profile.update(veto)
    body, audit = ask(
        monkeypatch, owner_state(weather=weather(**veto), spectral=image, soil=profile)
    )
    shown = body["answer_ar"]
    assert "0.32" in shown
    assert all(x not in shown for x in ("0.61", "24.2", "23.45"))
    ids = audit.await_args.kwargs["evidence_ids"]
    assert [s for s in ids if s.startswith("field-reading:")] == ["field-reading:spectral"]


@pytest.mark.parametrize("name", ["ec", "bulk_ec", "pore_water_ec"])
def test_negative_conductivity_not_reported(name):
    profile = soil((0, 30, {name: reading(-3.23, "dS/m", "sensor", LIVE)}))
    assert "-3.23" not in text(soil=profile)


def test_empty_primary_time_cannot_fallback_in_directed_answer():
    from services.ai_agronomist.field_answer import field_answer

    answer = field_answer(
        "temperature",
        "measurement_value_unverified",
        state=owner_state(weather=weather(valid_time="", observed_at=LIVE)),
        field_id=FIELD,
        tenant_id=TENANT,
        day=None,
        scene_indices=(),
        evidence_ids=(),
        harvest=None,
        now=NOW,
    )
    assert not answer.sources and "24.2" not in answer.text


@pytest.mark.parametrize("container", ["indices", "index_provenance"])
def test_spectral_group_veto_keeps_independent_weather(monkeypatch, container):
    _at_fixture_time(monkeypatch)
    image = spectral()
    image[container]["accepted"] = False
    body, audit = ask(monkeypatch, owner_state(weather=weather(), spectral=image))
    assert "24.2" in body["answer_ar"] and "0.61" not in body["answer_ar"]
    ids = audit.await_args.kwargs["evidence_ids"]
    assert [s for s in ids if s.startswith("field-reading:")] == ["field-reading:weather"]


@pytest.mark.parametrize("offset", ["+00:75", "+01:00:75"])
def test_malformed_offset_cannot_create_owner_reading(monkeypatch, offset):
    _at_fixture_time(monkeypatch)
    stamp = "2026-12-29T01:15:00" + offset
    image = spectral(ndvi=0.61, ndmi=0.32)
    image["index_provenance"]["ndvi"]["acquisition_date"] = stamp
    profile = soil((0, 30, {"soil_moisture": reading(23.45, "vwc_pct", "sensor", stamp)}))
    body, audit = ask(
        monkeypatch, owner_state(weather=weather(valid_time=stamp), soil=profile, spectral=image)
    )
    shown = body["answer_ar"]
    assert "0.32" in shown
    assert all(x not in shown for x in ("0.61", "24.2", "23.45"))
    ids = audit.await_args.kwargs["evidence_ids"]
    assert [s for s in ids if s.startswith("field-reading:")] == ["field-reading:spectral"]


@pytest.mark.parametrize("scope", ["indices", "index_provenance", "ndvi"])
def test_nested_water_limit_follows_the_affected_measurement(monkeypatch, scope):
    from shared.ai.structured_advisory import publishable_catalog

    _at_fixture_time(monkeypatch)
    image = spectral(ndvi=0.61, ndmi=0.32)
    group = image["index_provenance"]["ndvi"] if scope == "ndvi" else image[scope]
    group["limitations"] = STRESS_ONLY
    current = owner_state(weather=weather(), spectral=image)
    catalog = publishable_catalog(current, field_id=FIELD)
    assert "/weather/products/current/temperature_c" in catalog
    assert "/spectral/indices/ndvi" not in catalog
    assert ("/spectral/indices/ndmi" in catalog) == (scope == "ndvi")
    shown = ask(monkeypatch, current, {"question": "كم NDVI؟"})[0]["answer_ar"]
    assert "NDVI 0.61" in shown and NO_PROOF in shown
