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


@pytest.mark.parametrize(
    "markers",
    [
        {"source": "imputed", "method": "linear"},
        {"source": "estimated"},
        {"source": "sensor", "imputed": True},
        {"estimated": True},
        {"is_imputed": True},
        {"imputation_method": "forward_fill"},
        {"method": "sensor:soil_ec"},
        {"source": ["sensor"]},
        {"estimated": "false"},
    ],
)
def test_batch_does_not_relabel_substitutions_as_sensor_evidence(markers):
    row = {**_SCOPE, "type": "soil_moisture", "value": 39, "timestamp": "2025-01-01T00:00:00Z"}
    measured = {**row, "source": "sensor", "method": "sensor:soil_moisture", "imputed": False}
    result = ingest_batch([{**row, **markers}, measured, row])
    assert result["rejected_count"] == 1
    assert result["rejections"][0]["index"] == 0
    assert result["accepted_count"] == 2
    assert result["observations"][0] == result["observations"][1]


def test_batch_constant_reading_warning_is_scoped_and_not_based_on_duplicate_times():
    from datetime import UTC, datetime, timedelta

    start = datetime(2025, 1, 1, tzinfo=UTC)
    rows = [
        {
            **_SCOPE,
            "type": "soil_moisture",
            "value": 30,
            "timestamp": (start + timedelta(minutes=30 * i)).isoformat(),
        }
        for i in range(48)
    ]
    result = ingest_batch(rows[::-1])
    assert len(result["warnings"]) == 1 and result["accepted_count"] == 48
    for other in (
        {"tenant_id": "other"},
        {"field_id": "other"},
        {"device_id": "d2"},
        {"channel_id": "other"},
        {"type": "soil_ec", "value": 1},
        {"value": 30.1},
        {"timestamp": "2025-01-01T01:00:00+01:00"},
    ):
        assert not ingest_batch([*rows[:-1], {**rows[-1], **other}])["warnings"]
    assert not ingest_batch(rows[:1] * 100)["warnings"]


def test_conflicting_same_timestamp_does_not_create_constant_sensor_evidence():
    from datetime import UTC, datetime, timedelta

    from core.sensor_intake import concentration_type

    assert concentration_type(None) is None
    start = datetime(2025, 1, 1, tzinfo=UTC)
    rows = [
        {
            **_SCOPE,
            "type": "soil_moisture",
            "value": 30,
            "timestamp": (start + timedelta(minutes=30 * i)).isoformat(),
        }
        for i in range(48)
    ]
    assert ingest_batch(rows)["warnings"]
    result = ingest_batch([*rows, {**rows[0], "value": 31}])
    assert result["accepted_count"] == 49
    assert not result["warnings"]
