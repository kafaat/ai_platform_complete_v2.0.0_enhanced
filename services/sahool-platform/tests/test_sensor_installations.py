"""Sensor reference and unit contracts shared by manual intake and device telemetry."""

from datetime import UTC, datetime, timedelta

import pytest
from api.device_models import DeviceRequest, TelemetryBatch, TelemetryRequest
from core.sensor_intake import ingest_batch, ingest_reading
from pydantic import ValidationError

SCOPE = dict(tenant_id="t", field_id="f", device_id="d")
STAMP = "2024-01-01T10:00:00Z"


@pytest.mark.parametrize(
    ("sensor", "unit", "value", "metadata"),
    [
        ("channel_level", "cm", 0, {"outlet_id": "gate"}),
        ("gate_position", "%", 100, {"outlet_id": "gate"}),
        ("sap_flow", "L/h", 0, {"tree_id": "tree", "stage": "ripening"}),
        ("fruit_diameter", "mm", 23.5, {"tree_id": "tree", "stage": "ripening", "fruit_id": "f1"}),
    ],
)
def test_explicit_installation_and_unit(sensor, unit, value, metadata):
    sample = dict(
        **SCOPE, sensor_type=sensor, unit=unit, value=value, timestamp_iso=STAMP, **metadata
    )
    reading = ingest_reading(**sample)
    assert reading.accepted
    assert {k: reading.observation[k] for k in metadata} == metadata
    assert reading.observation["unit"] == unit and reading.observation["value"] == value
    for change in (
        {"value": True},
        {"value": -1},
        {"value": 10**12},
        {"unit": None},
        {"unit": "m"},
        {"timestamp_iso": None},
        {"device_id": None},
        {next(iter(metadata)): None},
    ):
        assert not ingest_reading(**{**sample, **change}).accepted


def test_constant_stream_warning_does_not_combine_fruits():
    at = datetime.now(UTC) - timedelta(days=1)
    rows = [
        dict(
            **SCOPE,
            type="fruit_diameter",
            unit="mm",
            value=20,
            tree_id="tree",
            stage="growth",
            fruit_id="one" if i % 2 else "two",
            timestamp=(at + timedelta(seconds=i)).isoformat(),
        )
        for i in range(48)
    ]
    result = ingest_batch(rows)
    assert result["accepted_count"] == 48 and not result["warnings"]
    assert ingest_batch([{**r, "fruit_id": "one"} for r in rows])["warnings"]


@pytest.mark.parametrize(
    "binding",
    [
        dict(outlet_id="west"),
        dict(tree_id="tree"),
        dict(tree_id="tree", field_id="f", outlet_id="west"),
        dict(field_id="f", channel_max_cm=44),
        dict(field_id="f", outlet_id="west", channel_max_cm=True),
        dict(field_id="f", outlet_id="west", channel_max_cm=-2),
        dict(tree_id=" ", field_id="f"),
    ],
)
def test_installation_cannot_be_ambiguous(binding):
    with pytest.raises(ValidationError):
        DeviceRequest(name="meter", type="other", **binding)


def test_batch_requires_explicit_individual_clocks_and_cannot_override_scope():
    sample = {"sensor_type": "temperature", "value": 2, "recorded_at": STAMP}
    for rows in (
        [],
        [sample] * 1001,
        [{**sample, "tenant_id": "other"}],
        [{**sample, "device_id": "other"}],
        [{**sample, "recorded_at": None}],
    ):
        with pytest.raises(ValidationError):
            TelemetryBatch(readings=rows)
    with pytest.raises(ValidationError):
        TelemetryRequest(**sample, readings=[sample])
