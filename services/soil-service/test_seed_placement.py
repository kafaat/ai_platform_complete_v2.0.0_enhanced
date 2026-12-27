"""A measured seed depth: what the service binds itself, and what it refuses."""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import pytest
import seed_placement

from shared.contracts.soil import SoilObservation

pytestmark = pytest.mark.unit

NOW = datetime(2026, 12, 27, 12, tzinfo=UTC)
CLAIMS = {"season_id": "s-1", "surface_reference": "finished_mineral_soil_surface"}


def reading(**changes) -> SoilObservation:
    body = {
        "tenant_id": "11111111-1111-4111-8111-111111111111",
        "field_id": "f-1",
        "property": "sowing_depth",
        "value": 32,
        "unit": "mm",
        "depth_from_cm": 0,
        "depth_to_cm": 10,
        "observed_at": NOW - timedelta(hours=1),
        "source_type": "field",
        "source_id": "row 4, plant 7",
        "procedure_id": "manual-seed-placement.v1",
        "idempotency_key": "from-the-client",
        "provenance": CLAIMS,
        **changes,
    }
    return SoilObservation(**{k: v for k, v in body.items() if v is not ...})


def stored(actor="u-1", **changes):
    return seed_placement.placement_record(reading(**changes), actor, now=NOW)


def test_the_signed_in_person_is_the_observer_whatever_the_request_says():
    claims = {
        **CLAIMS,
        "observer_id": "somebody else",
        "custody_status": "verified",
        "physical_verification": True,
        "evidence_ref": " photo-9 ",
        "anything": "more",
    }
    assert stored(provenance=claims).provenance == {
        "season_id": "s-1",
        "surface_reference": "finished_mineral_soil_surface",
        "observer_id": "u-1",
        "custody_status": "authenticated_operator_report_unverified",
        "physical_verification": False,
        "evidence_ref": "photo-9",
    }


def test_a_sample_has_one_identity_whoever_sends_it_and_no_two_samples_share_one():
    first = stored()
    again = stored(
        actor="u-2", idempotency_key="other", value=3.2, unit="cm", source_id=" row 4, plant 7 "
    )
    assert (first.observation_id, first.idempotency_key) == (
        again.observation_id,
        again.idempotency_key,
    )
    assert (again.value, again.unit) == (32, "mm")
    others = [
        stored(source_id="row 4"),
        stored(field_id="f-2"),
        stored(provenance={**CLAIMS, "season_id": "s-2"}),
        stored(tenant_id="22222222-2222-4222-8222-222222222222"),
    ]
    assert len({first.idempotency_key, *(o.idempotency_key for o in others)}) == 5


def test_a_time_is_kept_as_the_same_instant_and_receipt_is_the_services_own():
    local = datetime.fromisoformat("2026-12-27T13:30:00+03:00")
    row = stored(observed_at=local, received_at=NOW - timedelta(minutes=5))
    assert (row.observed_at, row.received_at) == (local, NOW)
    assert row.observed_at.tzinfo is UTC


@pytest.mark.parametrize(
    ("changes", "reason"),
    [
        ({"source_id": "  "}, "placement_sample_id_required"),
        ({"source_id": "x" * 161}, "placement_sample_id_required"),
        ({"zone_id": "z" * 129}, "placement_zone_id_required"),
        ({"calibration_id": "c" * 161}, "placement_calibration_id_required"),
        ({"source_id": "row\x004"}, "placement_text_invalid"),
        ({"supersession_reason": "mis\x00read"}, "placement_text_invalid"),
        ({"provenance": {**CLAIMS, "plot_id": "\ud83d"}}, "placement_text_invalid"),
        ({"provenance": {**CLAIMS, "season_id": 7}}, "placement_season_id_required"),
        ({"provenance": {**CLAIMS, "plot_id": " "}}, "placement_plot_id_required"),
        ({"provenance": {"season_id": "s-1"}}, "placement_method_not_declared"),
        ({"procedure_id": "lab"}, "placement_method_not_declared"),
        ({"source_type": "sensor"}, "placement_method_not_declared"),
        ({"value": True}, "placement_value_or_unit_invalid"),
        ({"value": "32"}, "placement_value_or_unit_invalid"),
        ({"value": None}, "placement_value_or_unit_invalid"),
        ({"value": float("nan")}, "placement_value_or_unit_invalid"),
        ({"unit": "in"}, "placement_value_or_unit_invalid"),
        ({"unit": None}, "placement_value_or_unit_invalid"),
        ({"depth_to_cm": ...}, "placement_sample_band_required"),
        ({"depth_from_cm": ...}, "placement_sample_band_required"),
        ({"value": 101}, "placement_outside_sample_band"),
        ({"depth_from_cm": 4}, "placement_outside_sample_band"),
        ({"value": 310, "depth_to_cm": 31}, "placement_outside_sample_band"),
        ({"depth_to_cm": 10.005}, "placement_sample_band_too_precise"),
        ({"observed_at": NOW + timedelta(minutes=3), "received_at": NOW + timedelta(minutes=3)},
         "placement_time_in_the_future"),
        ({"observed_at": NOW - timedelta(days=400, minutes=1)}, "placement_time_too_old"),
        ({"observed_at": datetime.fromisoformat("0001-01-01T00:00:00+03:00")},
         "placement_time_too_old"),
    ],
)  # fmt: skip
def test_what_cannot_be_read_as_a_measured_depth_is_refused_by_name(changes, reason):
    with pytest.raises(ValueError, match=f"^{reason}$"):
        stored(**changes)


def test_the_edges_are_measurements_too():
    assert stored(value=0).value == 0
    assert stored(value=100).value == 100
    assert stored(value=300, depth_to_cm=30).value == 300
    # A seed at the very bottom of the hole, whatever tenth of a millimetre that is.
    for tenths in range(1, 3001):
        depth = tenths / 10
        assert stored(value=depth, depth_to_cm=tenths / 100).value == depth
    row = stored(source_id="x" * 160, zone_id=f" {'z' * 128} ", calibration_id=f" {'c' * 160} ")
    assert (row.zone_id, row.calibration_id) == ("z" * 128, "c" * 160)
    assert stored(source_id=r"\u0000").source_id == r"\u0000"  # six typed characters, no NUL
    assert stored(observed_at=NOW - timedelta(days=400)).observed_at == NOW - timedelta(days=400)
    ahead = NOW + timedelta(seconds=100)
    assert stored(observed_at=ahead, received_at=ahead).observed_at == ahead


def test_a_claim_nested_without_end_is_refused_by_name():
    deep: list = []
    for _ in range(5000):
        deep = [deep]
    with pytest.raises(ValueError, match="^placement_text_invalid$"):
        stored(provenance={**CLAIMS, "note": deep})
