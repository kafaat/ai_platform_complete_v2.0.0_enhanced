from datetime import UTC, datetime, timezone

from evidence_adapters import observations_from_properties
from profile_composer import compose_snapshot

from shared.contracts.soil import SoilObservationSource, validate_soil_use

NOW = datetime.now(UTC)
TENANT = "11111111-1111-4111-8111-111111111111"


def _rows(observations):
    return [
        {
            "observation_id": o.observation_id,
            "property": o.property,
            "value_json": o.value,
            "unit": o.unit,
            "depth_from_cm": o.depth_from_cm,
            "depth_to_cm": o.depth_to_cm,
            "observed_at": o.observed_at,
            "source_type": o.source_type.value,
            "source_id": o.source_id,
            "quality_status": o.quality_status.value,
            "confidence": o.confidence,
        }
        for o in observations
    ]


def test_soilgrids_stays_modelled_and_high_risk_blocked():
    obs = observations_from_properties(
        tenant_id=TENANT,
        field_id="f1",
        source_type=SoilObservationSource.SOILGRIDS,
        source_id="sg:v2",
        properties={"texture": "sandy_loam", "ph": 7.7},
        observed_at=NOW,
    )
    snap = compose_snapshot(tenant_id=TENANT, field_id="f1", observations=_rows(obs))
    assert snap.evidence_level.value == "modelled"
    assert validate_soil_use(snap, "sampling_plan").allowed
    assert not validate_soil_use(snap, "gypsum_rate").allowed


def test_approved_lab_with_hydraulics_can_authorize_high_risk_use():
    obs = observations_from_properties(
        tenant_id=TENANT,
        field_id="f1",
        source_type=SoilObservationSource.LABORATORY,
        source_id="lab-1",
        approved=True,
        observed_at=NOW,
        properties={
            "ph": 7.4,
            "ec": 1.2,
            "field_capacity": 0.30,
            "wilting_point": 0.14,
            "rootable_depth": 90,
            "bulk_density": 1.35,
        },
    )
    snap = compose_snapshot(tenant_id=TENANT, field_id="f1", observations=_rows(obs))
    assert snap.evidence_level.value == "lab_verified"
    assert snap.quality_gate.executable
    assert validate_soil_use(snap, "gypsum_rate").allowed


def test_unapproved_lab_is_uncalibrated_and_cannot_unlock_high_risk():
    obs = observations_from_properties(
        tenant_id=TENANT,
        field_id="f1",
        source_type=SoilObservationSource.LABORATORY,
        source_id="lab-2",
        approved=False,
        observed_at=NOW,
        properties={"ph": 7.4, "field_capacity": 0.30, "wilting_point": 0.14, "rootable_depth": 90},
    )
    assert all(o.quality_status.value == "uncalibrated" for o in obs)


# ── EC identity: ``ec`` is ECe; sensor EC is bulk EC; lab EC is routed by method ──
def _lab_ec(properties, methods=None):
    return observations_from_properties(
        tenant_id=TENANT,
        field_id="f1",
        source_type=SoilObservationSource.LABORATORY,
        source_id="lab-x",
        properties=properties,
        method_by_property=methods or {},
        observed_at=NOW,
        approved=True,
    )[0]


def test_lab_ec_dsm_is_routed_by_its_extraction_method():
    # Measured on main: a 1:5 extract posted as ec_dsm landed in the ECe slot "ec".
    one_to_five = _lab_ec({"ec_dsm": 3.0}, {"ec": "soil_water_1_5"})
    assert one_to_five.property == "ec_1_5"
    assert one_to_five.provenance["method_code"] == "soil_water_1_5"
    assert _lab_ec({"ec_dsm": 3.0}).property == "ec_unspecified"
    assert _lab_ec({"ec_dsm": 3.0}, {"ec": "made_up"}).property == "ec_unspecified"


def test_lab_ece_keeps_the_ec_slot():
    assert _lab_ec({"ec_dsm": 3.0}, {"ec": "saturated_paste"}).property == "ec"
    assert _lab_ec({"ec": 3.0}).property == "ec"  # the canonical name already means ECe
    assert _lab_ec({"ec": 3.0}, {"ec": "soil_water_1_5"}).property == "ec_1_5"


def test_sensor_ec_posted_as_evidence_is_never_lab_ece_in_the_profile():
    obs = observations_from_properties(
        tenant_id=TENANT,
        field_id="f1",
        source_type=SoilObservationSource.SENSOR,
        source_id="probe-1",
        properties={"ec": 9.0},
        observed_at=NOW,
    )
    props = compose_snapshot(tenant_id=TENANT, field_id="f1", observations=_rows(obs)).model_dump(
        mode="json"
    )["layers"][0]["properties"]
    assert "ec" not in props and props["bulk_ec"]["value"] == 9.0


def _sensor_ec_row(prop):
    return {
        "observation_id": f"sob-{prop}",
        "property": prop,
        "value_json": 9.0,
        "unit": "dS/m",
        "depth_from_cm": 0,
        "depth_to_cm": 30,
        "observed_at": NOW,
        "source_type": "sensor",
        "source_id": "probe-1",
        "quality_status": "uncalibrated",
        "confidence": 0.65,
    }


def test_profile_never_selects_sensor_ec_as_ece():
    lab = _rows(
        observations_from_properties(
            tenant_id=TENANT,
            field_id="f1",
            source_type=SoilObservationSource.LABORATORY,
            source_id="lab-x",
            properties={"ph": 7.9, "ec": 2.1},
            observed_at=NOW,
            approved=True,
        )
    )
    for legacy_prop in ("ec", "bulk_ec"):  # rows stored before the fix carry "ec"
        sensor_only = compose_snapshot(
            tenant_id=TENANT, field_id="f1", observations=lab[:1] + [_sensor_ec_row(legacy_prop)]
        ).model_dump(mode="json")
        props = sensor_only["layers"][0]["properties"]
        assert "ec" not in props, legacy_prop
        assert props["bulk_ec"]["selected_source"] == "sensor"
        both = compose_snapshot(
            tenant_id=TENANT, field_id="f1", observations=lab + [_sensor_ec_row(legacy_prop)]
        ).model_dump(mode="json")["layers"][0]["properties"]
        assert both["ec"]["selected_source"] == "laboratory" and both["ec"]["value"] == 2.1
        assert both["bulk_ec"]["value"] == 9.0
