"""Reading boundaries in the user-facing chat answer, including the inventory shortcut."""

import json
from datetime import UTC, datetime, timedelta

import pytest

from tests_v9.test_advisor_field_matrix import QUESTIONS, READINGS, _snapshot
from tests_v9.test_advisor_shows_measurements import ask, imagery
from tests_v9.test_b6m4_structured_advisory import OTHER, rehash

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
    assert "24.2" not in body["answer_ar"]
    assert not body["annotations"].get("canonical_field_state")
    assert not body["annotations"].get("reading_sources")
    assert "24.2" not in json.dumps(body["annotations"])


@pytest.mark.parametrize("confidence", [None, False, 0.7999, 1.5])
def test_untrusted_lab_score_does_not_prove_surface(monkeypatch, current, confidence):
    current["soil"]["layers"][0]["properties"]["ec"]["confidence"] = confidence
    assert "6.4" not in _chat(monkeypatch, current, "ما ملوحة السطح؟")["answer_ar"]


def test_a_deeper_critical_reading_requires_review(monkeypatch, current):
    from tests_v9.test_advisor_shows_measurements import reading

    current["soil"]["layers"].append(
        {
            "depth_from_cm": 30,
            "depth_to_cm": 60,
            "properties": {"ec": reading(9.2, "dS/m", at=current["as_of_time"])},
        }
    )
    shown = _chat(monkeypatch, current, "ما ملوحة السطح؟")["answer_ar"]
    assert "حرجة" in shown and "6.4" not in shown and "9.2" not in shown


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
