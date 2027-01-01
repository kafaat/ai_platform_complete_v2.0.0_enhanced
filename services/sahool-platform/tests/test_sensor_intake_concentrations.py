"""Contract tests for ambient particulate matter and water oxygen intake."""

import pytest
from core.sensor_intake import ingest_batch, ingest_reading

_SCOPE = {"tenant_id": "t", "field_id": "f", "device_id": "d"}


@pytest.mark.parametrize(
    ("name", "unit", "observable", "stored", "method"),
    [
        ("PM1", "ug/m3", "pm1_ug_m3", "µg/m³", "pm1"),
        ("pm2.5", "μg/m³", "pm2_5_ug_m3", "µg/m³", "pm2_5"),
        ("pm2_5", "µg/m3", "pm2_5_ug_m3", "µg/m³", "pm2_5"),
        ("PM10", "µg/m³", "pm10_ug_m3", "µg/m³", "pm10"),
        ("do_mg_l", "mg/l", "dissolved_oxygen_mg_l", "mg/L", "dissolved_oxygen"),
        ("dissolved_oxygen", "mg/L", "dissolved_oxygen_mg_l", "mg/L", "dissolved_oxygen"),
    ],
)
def test_sensor_contract(name, unit, observable, stored, method):
    stamp = "2025-05-01T01:23:45Z"
    result = ingest_reading(**_SCOPE, sensor_type=name, value=0, unit=unit, timestamp_iso=stamp)
    assert result.accepted and not result.warnings_ar
    assert result.observation == dict(
        _SCOPE,
        observable_id=observable,
        unit=stored,
        method="sensor:" + method,
        value=0,
        measured_at=stamp,
        source="sensor",
        confidence="medium",
    )
    implicit = ingest_reading(**_SCOPE, sensor_type=name, value=1, timestamp_iso=stamp)
    assert implicit.accepted and implicit.observation["unit"] == stored and implicit.warnings_ar


@pytest.mark.parametrize(
    ("name", "unit"),
    [
        ("do_mg_l", "%"),
        ("dissolved_oxygen", "Mg/L"),
        ("do_mg_l", "µg/m³"),
        ("pm2.5", "mg/m³"),
        ("pm10", "mg/L"),
        ("pm1", " "),
        ("pm1", False),
    ],
)
def test_no_cross_unit_inference(name, unit):
    assert not ingest_reading(**_SCOPE, sensor_type=name, value=1, unit=unit).accepted


@pytest.mark.parametrize("value", [True, None, float("nan"), float("inf"), -1, 2**53, "42", {}])
def test_bad_concentration_does_not_drop_remaining_batch(value):
    result = ingest_batch(
        [{**_SCOPE, "type": "do_mg_l", "value": value}, {**_SCOPE, "type": "pm2.5", "value": 1.3}]
    )
    assert result["accepted_count"] == result["rejected_count"] == 1
    assert result["rejections"][0]["index"] == 0
    assert result["observations"][0]["value"] == 1.3


def test_non_text_sensor_does_not_drop_next_manual_measurement():
    result = ingest_batch(
        [{**_SCOPE, "type": ["pm1"], "value": 1}, {**_SCOPE, "type": "pm1", "value": 0}]
    )
    assert result["rejected_count"] == 1 and result["observations"][0]["value"] == 0


def test_duplicate_workspace_channel_cannot_overwrite_existing_measurement(monkeypatch):
    from core import sensor_intake

    source = sensor_intake._catalog_source()
    duplicate = {**source["workspace_only"][0], "id": next(iter(sensor_intake.MEASUREMENT_CODES))}
    monkeypatch.setattr(
        sensor_intake, "_catalog_source", lambda: {**source, "workspace_only": [duplicate]}
    )
    with pytest.raises(ValueError, match="duplicate_workspace_channel"):
        sensor_intake._specs.__wrapped__()


@pytest.mark.parametrize(
    "bad",
    [None, True, 10**5000, float("inf"), "4.5", {}],
    ids=["none", "bool", "huge", "inf", "string", "object"],
)
def test_bad_generic_measurements_do_not_drop_automatic_concentrations(bad):
    result = ingest_batch(
        [
            None,
            {**_SCOPE, "type": "air_temperature", "value": bad, "unit": "F"},
            {**_SCOPE, "type": "soil_ec", "value": 1, "unit": {}},
            {**_SCOPE, "type": "pm2.5", "value": 0.3, "unit": "µg/m³"},
        ]
    )
    assert [r["index"] for r in result["rejections"]] == [0, 1, 2]
    assert result["accepted_count"] == 1
    assert result["observations"][0]["observable_id"] == "pm2_5_ug_m3"
