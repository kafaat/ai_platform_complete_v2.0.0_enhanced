"""Reading boundaries in the user-facing chat answer, including the inventory shortcut."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from services.ai_agronomist.evidence_answer import safe_end
from services.ai_agronomist.field_answer import field_answer
from tests_v9.test_advisor_field_matrix import QUESTIONS, READINGS, _snapshot
from tests_v9.test_advisor_shows_measurements import ask, imagery
from tests_v9.test_b6m4_structured_advisory import FIELD, OTHER, TENANT, rehash

pytestmark = pytest.mark.unit
INVENTORY = "ما آخر قياسات الحقل؟"


@pytest.fixture
def current():
    return _snapshot("verified", datetime.now(UTC).replace(microsecond=0))


def _chat(monkeypatch, current, question, **options):
    # Recompute the owner digests after *every* change. A broken digest would mask
    # bugs in the actual timestamp, depth, scope and unit checks.
    with monkeypatch.context() as wire:
        body, _ = ask(wire, rehash(current), {"question": question}, **options)
    assert body["answer_ar"] == body["message"]
    return body


@pytest.mark.parametrize("hours", [-3, 3], ids=["stale", "future"])
def test_inventory_omits_weather_outside_current_window(monkeypatch, current, hours):
    assert "24.2" in _chat(monkeypatch, current, INVENTORY)["answer_ar"]
    shifted = datetime.fromisoformat(current["as_of_time"]) + timedelta(hours=hours)
    stamp = shifted.isoformat()
    current["weather"]["products"]["current"].update(
        time=stamp, valid_time=stamp, observed_at=stamp
    )
    assert "24.2" not in _chat(monkeypatch, current, INVENTORY)["answer_ar"]


def test_inventory_omits_impossible_humidity(monkeypatch, current):
    current["weather"]["products"]["current"]["humidity_pct"] = 120
    assert "120" not in _chat(monkeypatch, current, INVENTORY)["answer_ar"]


def test_inventory_omits_future_lab_result(monkeypatch, current):
    assert "6.4" in _chat(monkeypatch, current, INVENTORY)["answer_ar"]
    future = datetime.fromisoformat(current["as_of_time"]) + timedelta(days=1)
    current["soil"]["layers"][0]["properties"]["ec"]["observed_at"] = future.isoformat()
    assert "6.4" not in _chat(monkeypatch, current, INVENTORY)["answer_ar"]


@pytest.mark.parametrize("defect", ["mixed_depth", "expired"])
def test_surface_salinity_requires_current_shallow_sample(monkeypatch, current, defect):
    question = QUESTIONS["salinity"][0]
    assert "ECe 6.4 dS/m" in _chat(monkeypatch, current, question)["answer_ar"]
    layer = current["soil"]["layers"][0]
    if defect == "mixed_depth":
        layer["depth_to_cm"] = 60
    else:
        old = datetime.fromisoformat(current["as_of_time"]) - timedelta(days=365)
        layer["properties"]["ec"]["observed_at"] = old.isoformat()
    assert "6.4" not in _chat(monkeypatch, current, question)["answer_ar"]


@pytest.mark.parametrize(
    ("intent", "path"),
    [
        ("moisture", ("soil", "layers", 0, "properties", "soil_moisture")),
        ("salinity", ("soil", "layers", 0, "properties", "ec")),
        ("irrigation", ("water", "evidence", "ledger")),
        ("weather", ("weather", "products", "current")),
        ("imagery", ("spectral", "index_provenance", "ndvi")),
    ],
)
def test_foreign_nested_record_is_not_a_witness(monkeypatch, current, intent, path):
    question = QUESTIONS[intent][0]
    value = READINGS[intent][1]
    assert value in _chat(monkeypatch, current, question)["answer_ar"]
    record = current
    for key in path:
        record = record[key]
    record["tenant_id"] = OTHER
    for prompt in (question, INVENTORY):
        response = _chat(monkeypatch, current, prompt)
        assert value not in response["answer_ar"]
        assert OTHER not in json.dumps(response["annotations"])


@pytest.mark.parametrize(
    ("available", "question"),
    [
        ("ndvi", "ما قيمة NDMI؟"),
        ("ndmi", "ما قيمة NDVI؟"),
        ("ndvi", "ما درجة حرارة الهواء؟"),
    ],
)
def test_a_selected_scene_does_not_answer_another_quantity(
    monkeypatch, current, available, question
):
    day = current["as_of_time"][:10]
    image = current["spectral"]
    image["indices"]["ndmi"] = 0.39
    image["index_provenance"]["ndmi"] = {
        "value": 0.39,
        "acquisition_date": day,
        "quality_status": "validated",
    }
    # Both products are in the snapshot, but only one scene is verified for this day.
    imagery(current, day)
    current["ai_context_pack"]["imagery_timeline"]["per_indicator"] = {
        available: {"available": True, "dates": [day]}
    }
    body, _ = ask(
        monkeypatch, rehash(current), {"question": question, "selected_imagery_date": day}
    )
    assert body["answer_ar"] == body["message"]
    assert all(value not in body["answer_ar"] for value in ("0.61", "0.39", "24.2"))


@pytest.mark.parametrize(
    "receipt",
    [{"persisted": True, "status": "recorded"}, {"persisted": False}],
    ids=["no-receipt-id", "not-persisted"],
)
def test_unconfirmed_receipt_cannot_publish_readings_or_snapshot(monkeypatch, current, receipt):
    question = QUESTIONS["weather"][0]
    assert "24.2" in _chat(monkeypatch, current, question)["answer_ar"]
    body = _chat(monkeypatch, current, question, receipt=receipt)
    assert body["answer_ar"].endswith(safe_end(question))
    assert "24.2" not in body["answer_ar"]
    assert not body["annotations"].get("canonical_field_state")
    assert not body["annotations"].get("reading_sources")
    assert "24.2" not in json.dumps(body["annotations"])


@pytest.mark.parametrize("confidence", [None, False, 0.7999, 1.5])
def test_untrusted_lab_score_does_not_prove_surface(monkeypatch, current, confidence):
    current["soil"]["layers"][0]["properties"]["ec"]["confidence"] = confidence
    assert "6.4" not in _chat(monkeypatch, current, "ما ملوحة السطح؟")["answer_ar"]


@pytest.mark.parametrize("question", ["ما ملوحة السطح؟", "هل أروي اليوم؟", INVENTORY])
@pytest.mark.parametrize("conflict", [True, False])
def test_a_deeper_critical_reading_requires_review(monkeypatch, current, question, conflict):
    from tests_v9.test_advisor_shows_measurements import reading

    current["soil"]["layers"].append(
        {
            "depth_from_cm": 30,
            "depth_to_cm": 60,
            "properties": {"ec": reading(9.2, "dS/m", at=current["as_of_time"])},
        }
    )
    if conflict:
        current["soil"]["conflicts"] = [{"property": "ec", "simultaneous": True}]
    response = _chat(monkeypatch, current, question)
    shown = response["answer_ar"]
    assert "حرجة" in shown and "مختص" in shown and shown.count("؟") == 1
    assert all(value not in shown for value in ("6.4", "9.2", "14.5"))
    assert response["advisory"]["requires_human_review"]


@pytest.mark.parametrize(
    "question",
    [
        "ما ملوحة مياه الري؟",
        "What is the water salinity?",
        "كم هطول اليوم؟",
        "ما قراءة الحموضة؟",
        "How much rain today?",
    ],
)
def test_a_different_quantity_cannot_answer(monkeypatch, current, question):
    shown = _chat(monkeypatch, current, question)["answer_ar"]
    assert "6.4" not in shown and "24.2" not in shown and "0 مم" not in shown and "؟" in shown


def test_sealed_harvest_does_not_claim_another_crop_or_current_season(monkeypatch, current):
    current["ai_context_pack"]["last_verified_harvest"] = {
        "available": True,
        "source": "verified_harvest",
        "harvest_digest": "a" * 64,
        "season_id": "previous",
        "crop": "wheat",
        "harvest_date": "2025-01-03",
        "actual_yield_kg_ha": 3430,
    }
    historical = _chat(monkeypatch, current, "ما غلة آخر حصاد؟")
    assert "3430 كغ/هكتار" in historical["answer_ar"]
    assert "2025-01-03" in historical["answer_ar"]
    assert "3430" not in _chat(monkeypatch, current, "What is the wheat yield?")["answer_ar"]
    assert "3430" not in _chat(monkeypatch, current, "What was the maize yield?")["answer_ar"]


def test_operation_requires_completed_event_and_does_not_echo_notes(monkeypatch, current):
    event = {
        "event_id": "op-id",
        "event_type": "operation.irrigation.completed",
        "occurred_at": current["as_of_time"],
        "payload": {"note": "UNTRUSTED_ECHO"},
    }
    current["ai_context_pack"]["operations_timeline"] = {
        "available": True,
        "events": [event],
        "total": 1,
    }
    q = "ما آخر عملية زراعية؟"
    answer = _chat(monkeypatch, current, q)["answer_ar"]
    assert "عملية مكتملة" in answer and "ري" in answer and "UNTRUSTED_ECHO" not in answer
    event["event_type"] = "operation.irrigation.planned"
    assert "لم أتحقق" in _chat(monkeypatch, current, q)["answer_ar"]


def test_the_last_operation_is_told_by_the_day_it_was_done(monkeypatch, current):
    def event(kind, day, **payload):
        return {
            "event_id": f"{kind}-{day}",
            "event_type": f"operation.{kind}.completed",
            "occurred_at": current["as_of_time"],
            "payload": {"performed_on": day, **payload},
        }

    def told(*events):
        current["ai_context_pack"]["operations_timeline"] = {
            "available": True,
            "events": list(events),
            "total": len(events),
        }
        return _chat(monkeypatch, current, "ما آخر عملية زراعية؟")["answer_ar"]

    watered = event("irrigation", "2025-03-04")
    # Typed in last, done first.
    assert "هي ري بتاريخ 2025-03-04." in told(event("planting", "2025-01-02"), watered)
    # Two works of one day have no order, and a work without its day has none either.
    assert "لم أتحقق" in told(event("planting", "2025-03-04"), watered)
    undated = event("irrigation", None)
    alone = told(undated)
    assert "تاريخ التنفيذ غير موثّق" in alone and current["as_of_time"][:10] not in alone
    assert "لم أتحقق" in told(undated, event("planting", current["as_of_time"][:10]))
    # A correction moves the day, and the completion event still carries the old one.
    corrected = event("irrigation", "2025-02-01", transition="correct")
    corrected["event_type"] = "activity.recorded"
    answer = told(watered, corrected)
    assert "لم أتحقق" in answer and "2025-03-04" not in answer


def test_selected_scene_never_announces_a_conflicting_index(monkeypatch, current):
    day = current["as_of_time"][:10]
    imagery(current, day)
    current["spectral"]["index_provenance"]["ndvi"]["value"] = 0.48
    body, _ = ask(monkeypatch, rehash(current), {"question": "NDVI", "selected_imagery_date": day})
    assert body["selected_imagery_scene_verified"]
    assert body["selected_imagery_measurements_available"] is False
    assert "0.61" not in body["answer_ar"]


def _told(monkeypatch, current, question, *events):
    current["ai_context_pack"]["operations_timeline"] = {
        "available": True,
        "events": list(events),
        "total": len(events),
    }
    return _chat(monkeypatch, current, question)["answer_ar"]


def _work(current, kind, activity, day, **payload):
    return {
        "event_id": f"{activity}-{day}",
        "event_type": kind,
        "occurred_at": current["as_of_time"],
        "payload": {"activity_type": activity, "performed_on": day, "status": "done", **payload},
    }


WATERED = "operation.irrigation.completed"


def test_finished_work_without_its_own_event_is_still_the_last(monkeypatch, current):
    ask_last = "ما آخر عملية زراعية؟"
    watered = _work(current, WATERED, "irrigation", "2025-03-04")
    for activity, label in (("pruning", "تقليم"), ("weeding", "إزالة الأعشاب")):
        later = _work(current, "activity.recorded", activity, "2025-03-13")
        told = _told(monkeypatch, current, ask_last, watered, later)
        assert f"هي {label} بتاريخ 2025-03-13." in told
        later["payload"]["status"] = "planned"
        assert "هي ري بتاريخ 2025-03-04." in _told(monkeypatch, current, ask_last, watered, later)


def test_work_on_a_day_to_come_is_not_finished(monkeypatch, current):
    ahead = (datetime.now(UTC) + timedelta(days=3)).date().isoformat()
    told = _told(
        monkeypatch, current, "ما آخر عملية زراعية؟", _work(current, WATERED, "irrigation", ahead)
    )
    assert ahead not in told and "لم أتحقق" in told


@pytest.mark.parametrize(("hour", "shown"), [(12, False), (20, False), (22, True)])
def test_tomorrow_is_shown_only_once_it_has_begun_at_the_farm(hour, shown):
    """At 22:00 UTC it is the next day in Yemen; at noon it is not."""
    now = datetime(2026, 12, 29, hour, tzinfo=UTC)
    current = _snapshot("complete", now)
    current["ai_context_pack"]["operations_timeline"] = {
        "available": True,
        "events": [_work(current, WATERED, "irrigation", "2026-12-30")],
        "total": 1,
    }
    told = field_answer(
        "متى آخر ري",
        "question_needs_context",
        state=rehash(current),
        field_id=FIELD,
        tenant_id=TENANT,
        day=None,
        scene_indices=(),
        evidence_ids=[f"field-memory:{FIELD}:events:1"],
        harvest=None,
        now=now,
    )
    assert (told is not None and "2026-12-30" in told.text) is shown


def test_a_sample_of_another_hour_with_the_same_value_is_not_the_surface(monkeypatch, current):
    """The value alone does not prove which sample it is."""
    ec = current["soil"]["layers"][0]["properties"]["ec"]
    other = {**ec, "source_type": "laboratory", "accepted": True}
    ec["alternatives"] = [other]
    assert "6.4" in _chat(monkeypatch, current, "ما ملوحة السطح؟")["answer_ar"]
    older = datetime.fromisoformat(ec["observed_at"]) - timedelta(days=5)
    ec["observed_at"] = older.isoformat()
    assert "6.4" not in _chat(monkeypatch, current, "ما ملوحة السطح؟")["answer_ar"]


@pytest.mark.parametrize("question", ["متى آخر ري", "When was the field last irrigated?"])
def test_the_day_of_the_last_irrigation_is_told(monkeypatch, current, question):
    watered = _work(current, WATERED, "irrigation", "2025-03-04")
    planted = _work(current, "operation.planting.completed", "planting", "2025-03-13")
    # A correction of other work leaves the irrigation's day alone.
    other = _work(current, "activity.recorded", "planting", "2025-03-12", transition="correct")
    told = _told(monkeypatch, current, question, watered, planted, other)
    assert "آخر ري مكتمل ظاهر في سجل الحقل بتاريخ 2025-03-04." in told and "14.5" not in told
    undated = _work(current, WATERED, "irrigation", None)
    alone = _told(monkeypatch, current, question, undated)
    assert "تاريخ التنفيذ غير موثّق" in alone and "2025" not in alone
    # The one without a day may be the later one.
    for events in ((undated, watered), (watered, undated)):
        assert "2025-03-04" not in _told(monkeypatch, current, question, *events)
    fixed = _work(current, "activity.recorded", "irrigation", "2025-02-01", transition="correct")
    told = _told(monkeypatch, current, question, watered, fixed)
    assert "لم أتحقق من تاريخ آخر ري" in told and "2025" not in told
    assert "لم أتحقق من تاريخ آخر ري" in _told(monkeypatch, current, question, planted)


@pytest.mark.parametrize("value", [-5, 100.5, 260])
def test_impossible_soil_moisture_is_not_shown(monkeypatch, current, value):
    current["soil"]["layers"][0]["properties"]["soil_moisture"]["value"] = value
    for question in (QUESTIONS["moisture"][0], INVENTORY):
        assert str(value) not in _chat(monkeypatch, current, question)["answer_ar"]


def test_a_higher_sample_of_the_same_depth_withholds_the_surface_value(monkeypatch, current):
    ec = current["soil"]["layers"][0]["properties"]["ec"]
    ec["alternatives"] = [{**ec, "source_type": "laboratory", "accepted": True, "value": 7.7}]
    shown = _chat(monkeypatch, current, "ما ملوحة السطح؟")["answer_ar"]
    assert "تعارض" in shown and "6.4" not in shown and "7.7" not in shown


def test_a_stale_or_undeclared_layer_is_not_answered_with(monkeypatch, current):
    question = QUESTIONS["moisture"][0]
    fresh = current["soil"]["layers"][0]["properties"]["soil_moisture"]
    old = datetime.fromisoformat(current["as_of_time"]) - timedelta(days=30)
    current["soil"]["layers"].append(
        {
            "depth_from_cm": 30,
            "depth_to_cm": 60,
            "properties": {"soil_moisture": {**fresh, "observed_at": old.isoformat()}},
        }
    )
    assert "22.5" not in _chat(monkeypatch, current, question)["answer_ar"]
    current["soil"]["layers"].pop()
    fresh["uncertainty"] = {"depth_declared": False}
    assert "22.5" not in _chat(monkeypatch, current, question)["answer_ar"]


@pytest.mark.parametrize(
    "question",
    [
        "كم حرارة الماء؟",
        "كم درجة حرارة مياه الري؟",
        "What was the last water temperature?",
        "Temperature of the irrigation water?",
    ],
)
def test_water_temperature_is_not_air_or_depletion(monkeypatch, current, question):
    body = _chat(monkeypatch, current, question)
    assert "gap:measurement_scope_unverified" in body["advisory"]["evidence_missing"]
    assert "24.2" not in body["answer_ar"] and "14.5" not in body["answer_ar"]
    assert not body["annotations"].get("reading_sources")


@pytest.mark.parametrize("key", ["tenant_id", "field_id"])
@pytest.mark.parametrize("source", ["imagery", "operations", "harvest"])
def test_foreign_nested_memory_cannot_be_exposed(monkeypatch, current, source, key):
    day = current["as_of_time"][:10]
    imagery(current, day)
    pack = current["ai_context_pack"]
    request = {"question": INVENTORY}
    if source == "imagery":
        pack["imagery_timeline"]["per_indicator"]["ndvi"][key] = OTHER
        request = {"question": "NDVI", "selected_imagery_date": day}
    elif source == "operations":
        pack["operations_timeline"] = {
            "available": True,
            "total": 1,
            "events": [{"payload": {key: OTHER}}],
        }
    else:
        pack["last_verified_harvest"] = {key: OTHER, "season_id": "previous"}
    body, _ = ask(monkeypatch, rehash(current), request)
    assert OTHER not in json.dumps(body["annotations"])
    assert not body.get("selected_imagery_scene_verified")
    assert not body.get("selected_imagery_measurements_available")
    assert "0.61" not in body["answer_ar"]
    assert not any(item.startswith("field-memory:") for item in body["evidence_ids"])


def test_dated_ndvi_survives_unrelated_ndmi_conflict(monkeypatch, current):
    day = current["as_of_time"][:10]
    imagery(current, day)
    image = current["spectral"]
    image["indices"]["ndmi"] = 0.39
    image["index_provenance"]["ndmi"] = {
        "value": 0.48,
        "acquisition_date": day,
        "quality_status": "validated",
    }
    body, _ = ask(monkeypatch, rehash(current), {"question": "NDVI", "selected_imagery_date": day})
    assert body["selected_imagery_measurements_available"] is True
    assert "NDVI 0.61" in body["answer_ar"]
    assert "0.39" not in body["answer_ar"] and "0.48" not in body["answer_ar"]


@pytest.mark.parametrize("defect", ["same_day", "another_zone", "partial", "explicit"])
def test_unresolved_ec_disagreements_still_block(monkeypatch, current, defect):
    product = current["soil"]
    item = product["layers"][0]["properties"]["ec"]
    prior = datetime.fromisoformat(item["observed_at"]) - timedelta(days=1)
    recent = {
        "value": item["value"],
        "source_type": "laboratory",
        "unit": "dS/m",
        "accepted": True,
        "confidence": 0.9,
        "observed_at": item["observed_at"],
    }
    old = {**recent, "value": 4.1, "observed_at": prior.isoformat()}
    item["alternatives"] = [recent, old]
    conflict = {"property": "ec", "depth_from_cm": 0, "depth_to_cm": 30, "candidate_count": 2}
    product["conflicts"] = [conflict]
    if defect == "same_day":
        old["observed_at"] = recent["observed_at"]
    elif defect == "another_zone":
        old["zone_id"] = "east"
    elif defect == "partial":
        conflict["candidate_count"] = 3
    else:
        conflict["simultaneous"] = True
    for question in ("ما ملوحة السطح؟", INVENTORY):
        assert "6.4" not in _chat(monkeypatch, current, question)["answer_ar"]


def test_weather_older_than_an_hour_is_not_told_as_current(monkeypatch, current):
    question = QUESTIONS["weather"][0]
    assert "24.2" in _chat(monkeypatch, current, question)["answer_ar"]
    stamp = datetime.fromisoformat(current["as_of_time"]) - timedelta(minutes=90)
    current["weather"]["products"]["current"].update(
        dict.fromkeys(("time", "valid_time", "observed_at"), stamp.isoformat())
    )
    assert "24.2" not in _chat(monkeypatch, current, question)["answer_ar"]


@pytest.mark.parametrize(
    "defect", ["out_of_range", "unverified", "another_value", "tomorrow", "not_a_number"]
)
def test_an_index_that_is_not_proved_is_not_told(monkeypatch, current, defect):
    question = QUESTIONS["imagery"][0]
    assert "0.61" in _chat(monkeypatch, current, question)["answer_ar"]
    image = current["spectral"]
    record = image["index_provenance"]["ndvi"]
    if defect == "out_of_range":
        image["indices"]["ndvi"] = record["value"] = 1.61
    elif defect == "unverified":
        record["quality_status"] = "degraded"
    elif defect == "another_value":
        record["value"] = 0.42
    elif defect == "not_a_number":
        record["value"] = "0.61"
    else:
        day = datetime.fromisoformat(current["as_of_time"]) + timedelta(days=1)
        image["acquisition_date"] = record["acquisition_date"] = day.date().isoformat()
    shown = _chat(monkeypatch, current, question)["answer_ar"]
    assert "0.61" not in shown and "0.42" not in shown and "1.61" not in shown


@pytest.mark.parametrize(
    "change",
    [{"confidence": None}, {"confidence": 0.79}, {"confidence": 1.5}, {"value": -6.4}, "a year"],
)
def test_inventory_omits_a_laboratory_salinity_that_does_not_count(monkeypatch, current, change):
    assert "6.4" in _chat(monkeypatch, current, INVENTORY)["answer_ar"]
    if change == "a year":
        old = datetime.fromisoformat(current["as_of_time"]) - timedelta(days=365)
        change = {"observed_at": old.isoformat()}
    current["soil"]["layers"][0]["properties"]["ec"].update(change)
    assert "6.4" not in _chat(monkeypatch, current, INVENTORY)["answer_ar"]
