"""Regression tests for adapter ambiguity, missing values and projection type safety."""

from pathlib import Path

import pytest

pytestmark = pytest.mark.unit


@pytest.fixture
def normalize(monkeypatch):
    monkeypatch.syspath_prepend(str(Path(__file__).resolve().parents[1]))
    from observation_mapping import normalize_observation

    return normalize_observation


@pytest.mark.parametrize("grouped", [True, False])
def test_aliases_and_partial_input(normalize, grouped):
    raw = {"fieldId": "f", "field_id": " f ", "value": False, "unused": 4, "location/lat": "2.5"}
    answer = normalize(raw, grouped=grouped)
    assert answer["value"] is False
    assert answer == {"field_id": "f", "value": False, **({"lat": 2.5} if grouped else {})}
    assert normalize({"value": 0}, grouped=grouped) == {"value": 0}
    with pytest.raises(ValueError, match="ambiguous_field_id"):
        normalize({**raw, "field_id": "g"}, grouped=grouped)


@pytest.mark.parametrize(
    ("raw", "error"),
    [
        ({"field_id": "f", "sub/field_id": "g"}, "ambiguous_field_id"),
        ({"g/value": 0, "value": False}, "ambiguous_value"),
        ({"g/value": {"a": 1}, "value": {"a": True}}, "ambiguous_value"),
        ({"a/value": 0, "b/observed_property": "moisture"}, "ambiguous_reading_group"),
        ({"g/lat": 91}, "invalid_lat"),
        ({"g/lng": False}, "invalid_lng"),
        ({"g/lng": "inf"}, "invalid_lng"),
        ({"observed_property": {}}, "invalid_observed_property"),
        ({"severity": 10}, "invalid_severity"),
        ({"value": [float("nan")]}, "invalid_json_number"),
    ],
)
def test_invalid_readings_have_stable_codes(normalize, raw, error):
    with pytest.raises(ValueError, match="^" + error + "$"):
        normalize(raw, grouped=True)
