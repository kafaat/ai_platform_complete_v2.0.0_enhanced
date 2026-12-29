"""Moisture in the directed answer and inventory, using freshly hashed owner fixtures."""

import re
from datetime import UTC, datetime, timedelta

import pytest

from tests_v9.test_advisor_field_matrix import _snapshot
from tests_v9.test_advisor_shows_measurements import ask, reading
from tests_v9.test_b6m4_structured_advisory import rehash

pytestmark = pytest.mark.unit

MOISTURE = "كم رطوبة التربة؟"
INVENTORY = "ما آخر قياسات الحقل؟"


@pytest.fixture(params=[MOISTURE, INVENTORY], ids=["focused", "inventory"])
def question(request):
    return request.param


@pytest.fixture
def current():
    return _snapshot("verified", datetime.now(UTC).replace(microsecond=0))


def _answer(monkeypatch, current, question):
    # Rehash every mutation so the test cannot pass just by breaking the owner digest.
    with monkeypatch.context() as wire:
        body, _ = ask(wire, rehash(current), {"question": question})
    assert body["answer_ar"] == body["message"]
    if question == INVENTORY:
        assert "الحرارة 24.2 °م" in body["answer_ar"]
    return body["answer_ar"]


@pytest.mark.parametrize(
    ("unit", "maximum", "label"),
    [
        ("vwc_pct", 100, "% حجميًا"),
        ("available_pct", 100, "% من الماء المتاح"),
        ("%", 100, "% (أساس النسبة غير معلن)"),
        ("m3/m3", 1, "م³/م³"),
        ("m³/m³", 1, "م³/م³"),
    ],
)
def test_moisture_bounds_before_display_rounding(
    monkeypatch, current, question, unit, maximum, label
):
    item = current["soil"]["layers"][0]["properties"]["soil_moisture"]
    item["unit"] = unit
    for value in (0, maximum):
        item["value"] = value
        shown = _answer(monkeypatch, current, question)
        assert f"رطوبة التربة {value} {label} (عمق 0–30 سم" in shown
    for value in (-5, 260, maximum + 0.00001):
        item["value"] = value
        shown = _answer(monkeypatch, current, question)
        assert not re.search(r"رطوبة التربة\s*[-+]?\d", shown), (value, shown)


def _add_deep_reading(current):
    deep = reading(37.8, "vwc_pct", "sensor", current["as_of_time"])
    current["soil"]["layers"].insert(
        0,
        {
            "depth_from_cm": 30,
            "depth_to_cm": 60,
            "properties": {"soil_moisture": deep},
        },
    )
    return deep


def test_a_stale_layer_cannot_pass_next_to_a_fresh_one(monkeypatch, current, question):
    deep = _add_deep_reading(current)
    shown = _answer(monkeypatch, current, question)
    assert "22.5 % حجميًا (عمق 0–30 سم" in shown
    assert "37.8 % حجميًا (عمق 30–60 سم" in shown
    old = datetime.fromisoformat(current["as_of_time"]) - timedelta(hours=5)
    deep["observed_at"] = old.isoformat()
    shown = _answer(monkeypatch, current, question)
    assert "37.8" not in shown and "22.5" not in shown
    if question == MOISTURE:
        assert "قديم" in shown


def test_a_default_layer_does_not_prove_the_sensor_depth(monkeypatch, current, question):
    item = current["soil"]["layers"][0]["properties"]["soil_moisture"]
    item["uncertainty"] = {"depth_declared": True}
    assert "22.5 % حجميًا (عمق 0–30 سم" in _answer(monkeypatch, current, question)
    item["uncertainty"]["depth_declared"] = False
    assert "22.5" not in _answer(monkeypatch, current, question)


def test_current_and_historical_disagreements_at_depth(monkeypatch, current, question):
    _add_deep_reading(current)
    conflict = {
        "property": "soil_moisture",
        "depth_from_cm": 30,
        "depth_to_cm": 60,
        "simultaneous": False,
    }
    current["soil"]["conflicts"] = [conflict]
    shown = _answer(monkeypatch, current, question)
    assert "22.5" in shown and "37.8" in shown
    conflict["simultaneous"] = True
    shown = _answer(monkeypatch, current, question)
    assert "22.5" not in shown and "37.8" not in shown
    if question == MOISTURE:
        assert "تعارض" in shown


def test_repeated_depth_cannot_be_presented_as_distinct_layers(monkeypatch, current, question):
    _add_deep_reading(current)
    current["soil"]["layers"][0].update(depth_from_cm=0, depth_to_cm=30)
    shown = _answer(monkeypatch, current, question)
    assert "22.5" not in shown and "37.8" not in shown
    if question == MOISTURE:
        assert "تعارض" in shown


@pytest.mark.parametrize("reverse", [True, False])
def test_bad_duplicate_cannot_hide_behind_order(monkeypatch, current, question, reverse):
    _add_deep_reading(current)
    rows = current["soil"]["layers"]
    rows[0].update(depth_from_cm=0, depth_to_cm=30)
    rows[0]["properties"]["soil_moisture"]["value"] = 260
    if reverse:
        rows.reverse()
    shown = _answer(monkeypatch, current, question)
    assert "22.5" not in shown and "260" not in shown
