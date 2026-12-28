"""Farm180 D — wheat roots, current lab ECe and one daily rainfall total."""

from datetime import UTC, date, datetime, timedelta

import pytest
from pydantic import ValidationError
from sahool_platform_path import ensure_platform_path

from tests_v9.test_canonical_root_zone_profile import _policy, _soil

ensure_platform_path()
pytestmark = pytest.mark.unit


def _wheat(soil, **kwargs):
    from api.canonical_root_zone_profile import build_canonical_root_zone_profile

    return build_canonical_root_zone_profile(
        tenant_id="tenant-1",
        field_id="fld-1",
        season_id="wheat-180",
        crop="wheat",
        phenology_progress=0.5,
        raw_fraction=0.5,
        root_policy=_policy() | {"policy_version": "wheat-test"},
        soil_profile=soil,
        **kwargs,
    )


def test_unusable_profile():
    soil = _soil()
    soil["generated_at"] = (datetime.now(UTC) + timedelta(days=1)).isoformat()
    assert not _wheat(soil).operational_eligible
    soil["layers"][0]["depth_from_cm"] = "bad"
    assert _wheat(soil)["reason"] == "invalid_soil_layer_geometry"


def test_current_accepted_paste_only_and_complete_root_depth():
    top = dict(
        depth_from_cm=0,
        depth_to_cm=20,
        current=True,
        accepted=True,
        ece=True,
        value=2.0,
        extraction_method="saturated_paste",
        analyte="ec_dsm",
        evidence_ref="a",
        sampled_on=date(2026, 12, 21),
    )
    deep = top | dict(depth_from_cm=20, depth_to_cm=80, value=5.0, evidence_ref="b")
    profile = _wheat(_soil(), soil_ece_layers=[deep, top])
    assert profile.soil_ec_ds_m == 4
    assert profile.evidence["soil_ec"]["samples"][0]["sampled_on"] == "2026-12-21"
    for change in (
        dict(current=False),
        dict(accepted=False),
        dict(ece=False),
        dict(extraction_method="ECpw"),
        dict(analyte="ecw_dsm"),
    ):
        result = _wheat(_soil(), soil_ece_layers=[top, deep | change], soil_ec_ds_m=1)
        assert result.soil_ec_ds_m is None
        assert result.evidence["soil_ec"]["covered_share"] == pytest.approx(1 / 3, abs=1e-4)
    assert _wheat(_soil(), soil_ece_layers=[], soil_ec_ds_m=1).soil_ec_ds_m is None
    conflict = _wheat(_soil(), soil_ece_layers=[top, deep], surface_status="conflicting")
    assert conflict.soil_ec_ds_m is None


def test_late_field_rain_wins_once_and_disputes_never_depend_on_delivery_order():
    from api.water_ledger_inputs import observed_rain_by_date

    day = date(2026, 12, 21)
    field = dict(date=str(day), precipitation_mm=8, source="gauge", source_kind="field_measured")
    station = field | dict(source="station", source_kind="station_observed", precipitation_mm=2)
    for days in ([station, field, field], [field, field, station]):
        assert observed_rain_by_date({"days": days})[day].rain_mm == 8
        assert not observed_rain_by_date({"days": [*days, field | dict(precipitation_mm=3), field]})


@pytest.mark.parametrize("top,bottom", [(0.001, 10), (0, 20.001), (0, 1_000_000)])
def test_device_depth_never_rounds_or_overflows(top, bottom):
    from api.device_models import TelemetryRequest

    with pytest.raises(ValidationError, match="depth must fit numeric"):
        TelemetryRequest(
            sensor_type="soil_moisture", value=12, depth_from_cm=top, depth_to_cm=bottom
        )


def test_legacy_partial_depth_does_not_alias_zero_or_a_nearby_channel():
    from api.soil_evidence_bridge import idempotency_key

    def key(top, bottom):
        return idempotency_key(
            device_id="probe",
            property_name="soil_moisture",
            observed_at=datetime(2026, 3, 1, tzinfo=UTC),
            depth_from_cm=top,
            depth_to_cm=bottom,
            channel_id="A",
        )

    assert key(None, 30) != key(0, 30) == key(-0.0, 30)
    assert key(0, 12345.61) != key(0, 12345.62)


def test_invalid_layer_blocks_even_with_a_complete_first_layer():
    soil = _soil()
    soil["layers"].append(None)
    assert _wheat(soil) == {"status": "blocked", "reason": "invalid_soil_layer_geometry"}
