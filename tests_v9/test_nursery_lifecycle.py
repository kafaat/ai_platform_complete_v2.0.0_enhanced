"""NUR-01/02/03/10–14, including the quantity checks in J05-C02 (pure scope)."""

from __future__ import annotations

import json
from copy import deepcopy
from datetime import UTC, datetime, timedelta
from pathlib import Path

import pytest
from pydantic import ValidationError

from shared.nursery import lifecycle as life

pytestmark = pytest.mark.unit
START = datetime(2026, 12, 1, 10, tzinfo=UTC)
SOW = {
    "inventory_batch_id": "bat-seed",
    "crop_id": "tomato",
    "variety_id": "fixture",
    "quantity": 100,
    "certificate_ref": "cert-A",
    "certificate_expiry": "2027-01-01",
    "purity_pct": 99,
    "germination_pct": 90,
    "evidence_ref": "seed-audit",
}


def event(state, kind, day=0, actor="operator", **data):
    payload = {"evidence_ref": f"{kind}-{day}", **data}
    cmd = life.COMMANDS[kind].model_validate(payload)
    life.apply(state, kind, cmd, actor, START + timedelta(days=day))
    assert json.loads(json.dumps(state, allow_nan=False)) == state
    if state["germinated_at"]:
        assert state["available"] + state["shipped"] + state["lost"] == state["seeded"]
        assert state["accepted"] + state["rejected"] + state["in_transit"] == state["shipped"]
        assert sum(state["losses"].values()) == state["lost"]


def refused(state, error, *args, **kwargs):
    before = deepcopy(state)
    with pytest.raises(ValueError, match=error):
        event(state, *args, **kwargs)
    assert state == before


def batch():
    state = {"tenant_id": "owner", "farm_id": "farm", "batch_id": "B"}
    event(state, "sow", **SOW)
    return state


def ready():
    state = batch()
    event(state, "germinate", 6, quantity=90, uniform=85)
    event(state, "loss", 6, quantity=5, reason="abnormal")
    event(state, "release", 7, actor="supervisor", quantity=85)
    return state


def delivered():
    state = ready()
    event(state, "dispatch", 8, shipment_id="sh", vehicle_ref="V1", quantity=85)
    event(state, "receive", 9, shipment_id="sh", quantity=85)
    return state


def test_j05_c02_two_partial_plantings_reject_parent_overdraw_and_preserve_original():
    state = ready()
    event(state, "dispatch", 8, shipment_id="sh", quantity=85, vehicle_ref="van-1")
    event(state, "receive", 8, shipment_id="sh", quantity=45)
    event(state, "receive", 9, shipment_id="sh", quantity=35, rejected=5, rejection_reason="damage")
    assert (state["lost"], state["rejected"], state["accepted"]) == (15, 5, 80)
    a = dict(shipment_id="sh", field_id="F1", season_id="S1", planting_id="A")
    b = dict(shipment_id="sh", field_id="F2", season_id="S2", planting_id="B")
    event(state, "transplant", 10, **a, quantity=40)
    first = deepcopy(state["plantings"]["A"])
    refused(state, "exceeds_accepted", "transplant", 11, **b, quantity=80)
    event(state, "transplant", 11, **b, quantity=40)
    assert state["plantings"]["A"] == first
    assert state["plantings"]["B"]["field_id"] == "F2"
    assert state["plantings"]["B"]["planted_at"] != first["planted_at"]
    assert state["sown_at"] == START.isoformat()
    event(state, "census", 18, planting_id="A", quantity=32)
    assert state["established"] is None
    event(state, "census", 19, planting_id="B", quantity=36)
    assert (state["planted"], state["established"], state["field_lost"]) == (80, 68, 12)
    assert state["lost"] == 15


def test_replant_limited_to_measured_vacancies_in_original_field_and_season():
    state = delivered()
    state["economics"] = {"closed": True}
    a = dict(shipment_id="sh", field_id="F", season_id="S", planting_id="A")
    b = {**a, "planting_id": "B", "replacement_for": "A"}
    event(state, "transplant", 10, quantity=70, **a)
    refused(state, "requires_census", "transplant", 11, quantity=5, **b)
    refused(state, "earlier_planting", "census", 10, planting_id="A", quantity=65)
    refused(state, "exceeds_planting", "census", 11, planting_id="A", quantity=71)
    event(state, "census", 11, planting_id="A", quantity=65)
    refused(state, "already_surveyed", "census", 11, planting_id="A", quantity=70)
    for k in ("field_id", "season_id"):
        refused(state, "scope_mismatch", "transplant", 12, quantity=5, **{**b, k: "X"})
    event(state, "transplant", 12, quantity=5, **b)
    assert state["established"] is None
    assert state["plantings"]["A"]["established"] == 65
    refused(state, "vacancies", "transplant", 12, quantity=1, **{**b, "planting_id": "C"})
    event(state, "census", 13, planting_id="B", quantity=0)
    assert state["field_lost"] == 10 and state["established"] == 65
    refused(state, "batch_closed", "release", 14, quantity=1)


def test_partial_receipts_do_not_create_stock_and_final_rejection_is_not_a_second_loss():
    state = ready()
    args = dict(shipment_id="sh", vehicle_ref="truck")
    event(state, "dispatch", 8, quantity=60, **args)
    refused(state, "shipment_id_reused", "dispatch", 8, quantity=1, **args)
    event(state, "receive", 9, shipment_id="sh", quantity=20)
    refused(state, "duplicate_receipt", "receive", 9, shipment_id="sh", quantity=20)
    refused(state, "exceeds_pending", "receive", 10, shipment_id="sh", quantity=41)
    refused(state, "rejection_reason", "receive", 10, shipment_id="sh", quantity=0, rejected=40)
    event(state, "receive", 10, shipment_id="sh", quantity=0, rejected=40, rejection_reason="crush")
    assert (state["in_transit"], state["available"], state["lost"]) == (0, 25, 15)
    refused(state, "loss_exceeds_stock", "loss", 11, quantity=40, reason="damage")


def test_gates_broken_chain_independent_review_loss_hold_and_certificate_expiry():
    state = batch()
    refused(state, "already_sown", "sow", **SOW)
    refused(state, "germination_required", "release", 2, actor="supervisor", quantity=1)
    refused(state, "impossible_germination", "germinate", 2, quantity=100, uniform=101)
    event(state, "germinate", 3, quantity=90, uniform=80)
    refused(state, "already_recorded", "germinate", 3, quantity=90, uniform=90)
    refused(state, "nonuniform", "release", 4, actor="supervisor", quantity=80)
    refused(state, "loss_exceeds_stock", "loss", 4, quantity=11, reason="abnormal")
    event(state, "loss", 4, quantity=10, reason="abnormal")
    refused(state, "independent_review", "release", 5, quantity=75)
    event(state, "release", 5, actor="supervisor", quantity=75)
    args = dict(shipment_id="sh", vehicle_ref="truck")
    refused(state, "release_required", "dispatch", 5, quantity=76, **args)
    event(state, "hold", 6, reason="net torn")
    refused(state, "release_required", "dispatch", 6, quantity=1, **args)
    refused(
        state,
        "new_inspection",
        "release",
        6,
        actor="supervisor",
        quantity=75,
        evidence_ref="release-5",
    )
    event(state, "release", 6, actor="supervisor", quantity=75)
    event(state, "loss", 7, quantity=2, reason="disease")
    refused(state, "release_required", "dispatch", 7, quantity=1, **args)
    event(state, "release", 8, actor="supervisor", quantity=75)
    refused(state, "expired", "dispatch", 33, quantity=1, **args)
    refused(state, "expired", "release", 33, actor="supervisor", quantity=1)
    refused(state, "out_of_order", "hold", 7, reason="late")


@pytest.mark.parametrize("qty", [0, -1, True, 1.0, "50", None, 10**30])
def test_sow_refuses_bad_counts(qty):
    with pytest.raises(ValidationError):
        life.Sow.model_validate({**SOW, "quantity": qty})


def test_sources_and_event_types():
    refused({}, "seed_grade", "sow", **{**SOW, "purity_pct": 82})
    refused({}, "expired", "sow", **{**SOW, "certificate_expiry": "2020-01-01"})
    refused({}, "sow_first", "germinate", quantity=0, uniform=0)
    with pytest.raises(ValidationError):
        life.Sow.model_validate({**SOW, "tenant_id": "x"})
    with pytest.raises(ValueError, match="wrong_lifecycle_command"):
        life.apply({}, "germinate", life.Sow(**SOW), "actor", START)
    state = batch()
    event(state, "germinate", 3, quantity=0, uniform=0)
    assert state["lost"] == 100
    refused(state, "exceeds_available", "release", 4, actor="qa", quantity=1)


def test_seed_advisory_missing_and_invalid_are_not_acceptable(monkeypatch):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services/sahool-platform")
    )
    from api.api_models import SeedSourceRequest
    from api.seed_and_practices import evaluate_seed_source, germination_rate

    for pct in (True, -1, 101, float("nan"), float("inf")):
        for key in ("purity_pct", "germination_pct"):
            with pytest.raises(ValidationError):
                SeedSourceRequest(certified=True, **{key: pct})
            args = {"certified": True, "purity_pct": 99, "germination_pct": 88, key: pct}
            assert evaluate_seed_source(**args)["acceptable"] is False
    # Clients that send more than the card asks are answered as before.
    assert SeedSourceRequest(certified=True, batch_id="ignored").certified is True
    assert not evaluate_seed_source(True)["acceptable"]
    assert not evaluate_seed_source(True, 99)["acceptable"]
    assert not evaluate_seed_source(False, 99, 90)["acceptable"]
    assert evaluate_seed_source(True, 95, 70)["acceptable"]
    assert not germination_rate(True, 1)["supported"]
    assert not germination_rate(0, 0)["supported"]
    assert germination_rate(0, 10)["germination_pct"] == 0


def test_seed_withdrawal_follows_source_and_stops_reinspection_and_dispatch():
    state = ready()
    event(state, "dispatch", 8, shipment_id="sh", quantity=5, vehicle_ref="van-1")
    revoke = dict(certificate_ref="cert-A", reason="supplier withdrawal", actor="auditor")
    refused(
        state,
        "certificate_mismatch",
        "withdraw_seed_certificate",
        9,
        **{**revoke, "certificate_ref": "cert-B"},
    )
    event(state, "withdraw_seed_certificate", 9, **revoke)
    state = json.loads(json.dumps(state))
    assert state["released"] == 0
    assert state["seed_certificate_withdrawal"]["by"] == "auditor"
    refused(state, "already_withdrawn", "withdraw_seed_certificate", 9, **revoke)
    refused(state, "certificate_withdrawn", "release", 10, actor="validator", quantity=10)
    refused(
        state,
        "certificate_withdrawn",
        "dispatch",
        10,
        shipment_id="x",
        quantity=1,
        vehicle_ref="truck",
    )
    # Keep accounting for the five that left before withdrawal.
    event(state, "receive", 11, shipment_id="sh", quantity=0, rejected=5, rejection_reason="recall")
    assert state["accepted"] == 0 and state["rejected"] == 5
    assert state["seed_certificate_withdrawal"]["ref"] == "withdraw_seed_certificate-9"


def test_census_correction_names_latest_receipt_and_keeps_replant_slots():
    state = delivered()
    a = dict(shipment_id="sh", field_id="F", season_id="S", planting_id="A")
    event(state, "transplant", 10, quantity=70, **a)
    refused(
        state,
        "supersession_mismatch",
        "census",
        11,
        planting_id="A",
        quantity=65,
        supersedes_ref="unknown",
    )
    event(state, "census", 11, planting_id="A", quantity=66)
    event(state, "census", 12, planting_id="A", quantity=64, supersedes_ref="census-11")
    assert state["established"] == 64
    refused(
        state,
        "supersession_mismatch",
        "census",
        13,
        planting_id="A",
        quantity=63,
        supersedes_ref="census-11",
    )
    refused(
        state,
        "reference_reused",
        "census",
        13,
        planting_id="A",
        quantity=63,
        supersedes_ref="census-12",
        evidence_ref="census-11",
    )
    event(state, "transplant", 13, quantity=5, **{**a, "planting_id": "B", "replacement_for": "A"})
    refused(
        state,
        "conflicts_with_replacements",
        "census",
        14,
        planting_id="A",
        quantity=66,
        supersedes_ref="census-12",
    )
    event(state, "census", 14, planting_id="A", quantity=65, supersedes_ref="census-12")
    assert state["established"] is None
    event(state, "census", 15, planting_id="B", quantity=3)
    assert (state["established"], state["field_lost"]) == (68, 7)
    assert state["plantings"]["A"]["census_history"]["census-11"]["quantity"] == 66


def test_clear_hold_does_not_issue_new_stock_or_allow_self_approval():
    state = batch()
    event(state, "hold", reason="review")
    refused(state, "germination_required", "clear_hold", actor="reviewer")
    event(state, "germinate", quantity=100, uniform=100)
    refused(state, "independent_review_required", "clear_hold")
    event(state, "clear_hold", actor="reviewer")
    assert state["released"] == 0 and state["hold"] is None
    event(state, "release", actor="reviewer", quantity=100)
    event(state, "dispatch", shipment_id="S", quantity=100, vehicle_ref="truck")
    event(state, "hold", 1, reason="second review")
    event(state, "clear_hold", 1, actor="reviewer")
    assert state["released"] == state["available"] == 0 and state["hold"] is None


def test_the_same_name_in_capitals_reviews_neither_a_release_nor_a_hold():
    review = "independent_review_required"
    # Who sowed, who counted the seedlings, who counted a loss, and who set the hold.
    state = batch()
    event(state, "germinate", actor="grower", quantity=100, uniform=100)
    event(state, "loss", actor="counter", quantity=5, reason="damage")
    for actor in ("OPERATOR", "Grower", "COUNTER"):
        refused(state, review, "release", actor=actor, quantity=90)
    event(state, "hold", actor="guard", reason="review")
    for actor in ("OPERATOR", "Grower", "COUNTER", "Guard"):
        refused(state, review, "clear_hold", actor=actor)
    refused(state, review, "release", actor="Guard", quantity=90)
    event(state, "clear_hold", actor="reviewer")
    event(state, "release", actor="reviewer", quantity=90)


def test_who_set_a_hold_does_not_lift_it_because_somebody_set_another():
    state = batch()
    event(state, "germinate", quantity=100, uniform=100)
    for actor, reason in (("guard", "disease"), ("second", "net torn"), ("third", "heat")):
        event(state, "hold", actor=actor, reason=reason, evidence_ref=f"seen-{actor}")
    assert [row["reason"] for row in state["hold"]["earlier"]] == ["disease", "net torn"]
    for actor in ("guard", "second", "third"):
        refused(state, "independent_review", "clear_hold", 1, actor=actor)
        refused(state, "independent_review", "release", 1, actor=actor, quantity=100)
        for kind, more in (("clear_hold", {}), ("release", {"quantity": 100})):
            old = {**more, "evidence_ref": f"seen-{actor}"}
            refused(state, "new_inspection_required", kind, 1, actor="reviewer", **old)
    event(state, "clear_hold", 1, actor="reviewer")
    event(state, "hold", 2, actor="third", reason="heat")
    assert "earlier" not in state["hold"]
    event(state, "release", 3, actor="guard", quantity=100)  # their hold was lifted by another


def test_who_counted_a_loss_does_not_release_because_somebody_counted_another():
    state = batch()
    event(state, "germinate", quantity=100, uniform=100)
    for actor in ("first", "second", "First", "second"):
        event(state, "loss", actor=actor, quantity=1, reason="damage")
    for actor in ("first", "second"):
        refused(state, "independent_review", "release", 1, actor=actor, quantity=90)
        event(state, "hold", 1, actor="guard", reason="review")
        refused(state, "independent_review", "clear_hold", 1, actor=actor)
    event(state, "clear_hold", 1, actor="reviewer")  # says nothing about the losses
    refused(state, "independent_review", "release", 1, actor="first", quantity=90)
    event(state, "release", 1, actor="reviewer", quantity=90)
    # That release reviewed what the first had counted. The latest count is still the second's.
    refused(state, "independent_review", "release", 2, actor="second", quantity=90)
    event(state, "loss", 2, actor="reviewer", quantity=1, reason="damage")
    event(state, "release", 3, actor="first", quantity=90)


def test_two_reviewers_can_go_on_releasing_what_the_other_counted():
    state = batch()
    event(state, "germinate", quantity=100, uniform=100)
    for day, (counter, other) in enumerate([("a", "b"), ("b", "a"), ("a", "b")], start=1):
        event(state, "loss", day, actor=counter, quantity=1, reason="damage")
        refused(state, "independent_review", "release", day, actor=counter, quantity=90)
        event(state, "release", day, actor=other, quantity=90)
        refused(state, "independent_review", "release", day, actor=counter, quantity=90)
        event(state, "hold", day, actor="guard", reason="review")
        refused(state, "independent_review", "clear_hold", day, actor=counter)
        event(state, "clear_hold", day, actor=other)


def test_late_planting_report_must_not_consume_tomorrows_receipt():
    def receipt(day):
        return {"arrived_on": (START + timedelta(days=day)).date().isoformat(), "accepted": 50}

    state = {
        "shipments": {"S": {"receipts": {"A": receipt(1), "B": receipt(3)}}},
        "plantings": {
            n: {
                "shipment_id": "S",
                "quantity": 50,
                "performed_on": (START + timedelta(days=n)).date().isoformat(),
            }
            for n in (1, 2)
        },
    }
    with pytest.raises(ValueError, match="planting_date_mismatch"):
        life.validate_planting_dates(state, "S", (START + timedelta(days=4)).date())
    state["plantings"][2]["performed_on"] = (START + timedelta(days=3)).date().isoformat()
    life.validate_planting_dates(state, "S", (START + timedelta(days=4)).date())


def test_hold_document_cannot_itself_prove_reinspection():
    state = ready()
    event(state, "hold", 8, reason="net", actor="operator", evidence_ref="ref")
    refused(state, "new_inspection", "release", 9, actor="qc", quantity=85, evidence_ref="ref")


def test_full_germination_correction_replaces_counts_before_disposition_only():
    state = batch()
    row = dict(
        quantity=91,
        uniform=90,
        method="tray_count",
        observed_at=(START + timedelta(days=2)).isoformat(),
    )
    refused(state, "full_seed_count", "germinate", 3, **row, sample_size=99)
    refused(state, "invalid_observation", "germinate", 1, **row)
    event(state, "germinate", 3, **row, sample_size=100)
    event(state, "germinate", 4, quantity=89, uniform=89, supersedes_ref="germinate-3")
    assert state["germination_history"]["germinate-3"]["age_days"] == 2
    assert (state["lost"], state["available"]) == (11, 89)
    refused(
        state,
        "reference_reused",
        "germinate",
        5,
        **row,
        supersedes_ref="germinate-4",
        evidence_ref="germinate-3",
    )
    event(state, "loss", 5, reason="mortality", quantity=2)
    refused(state, "disposition_exists", "germinate", 6, **row, supersedes_ref="germinate-4")


def test_manifest_and_receipt_reconciliation():
    state = ready()
    args = dict(shipment_id="X", quantity=60, vehicle_ref="truck")
    box = dict(box_id="A", tray_ids=["t1"], destination="field1", quantity=30)
    second = {**box, "box_id": "B", "tray_ids": ["t2"]}
    refused(state, "manifest_quantity", "dispatch", 8, **args, boxes=[box])
    refused(
        state, "duplicate_box", "dispatch", 8, **args, boxes=[box, {**second, "tray_ids": ["t1"]}]
    )
    refused(state, "tray_not_active", "dispatch", 8, **args, boxes=[box, second])
    state["trays"] = {t: dict(status="active", batch_id="B") for t in ("t1", "t2")}
    state["trays"]["t1"]["capacity_cells"] = 29
    refused(state, "exceeds_tray_capacity", "dispatch", 8, **args, boxes=[box, second])
    state["trays"]["t1"]["capacity_cells"] = 30
    event(state, "dispatch", 8, **args, boxes=[box, second])
    receipt = dict(shipment_id="X", quantity=50, rejected=10, rejection_reason="mixed", damaged=3)
    refused(state, "breakdown_mismatch", "receive", 9, **receipt, returned=5)
    event(state, "receive", 9, **receipt, returned=7)
    assert state["shipments"]["X"]["receipts"]["receive-9"]["returned"] == 7
    assert state["rejected"] == 10


def test_census_window_and_missing_stay_unknown_until_corrected():
    state = delivered()
    event(
        state,
        "transplant",
        10,
        quantity=60,
        field_id="F",
        season_id="S",
        planting_id="P",
        shipment_id="sh",
        census_window_days=5,
    )
    row = dict(planting_id="P", quantity=48, method="sample", missing=10)
    refused(state, "count_mismatch", "census", 12, **row, dead=12)
    refused(state, "outside_census_window", "census", 16, **row)
    event(state, "census", 16, **row, dead=2, observed_at=(START + timedelta(days=14)).isoformat())
    assert state["plantings"]["P"]["dead"] == 2
    assert state["established"] is state["field_lost"] is None
    event(
        state,
        "census",
        17,
        planting_id="P",
        quantity=55,
        dead=5,
        supersedes_ref="census-16",
        observed_at=(START + timedelta(days=15)).isoformat(),
    )
    assert (state["established"], state["field_lost"]) == (55, 5)


def test_count_correction_cannot_break_an_existing_annual_cost_basis():
    from shared.nursery import economics

    state = batch()
    event(state, "germinate", 2, quantity=50, uniform=50)
    cost = economics.Cost(
        source_ref="annual", category="land", amount="100", currency="YER", annual_output=50
    )
    economics.apply(state, "cost", cost, "finance", START + timedelta(days=2))
    for quantity in (100, 0):
        refused(
            state,
            "annual_output_inconsistent",
            "germinate",
            3,
            quantity=quantity,
            uniform=quantity,
            supersedes_ref="germinate-2",
        )


def test_a_tray_is_reserved_through_the_last_partial_receipt():
    from shared.nursery import measurements

    state = ready()
    state["trays"] = {
        "T": {"batch_id": "B", "status": "active", "uses": 1, "max_uses": 4, "capacity_cells": 45}
    }
    load = dict(
        quantity=40,
        vehicle_ref="truck",
        boxes=[dict(box_id="box", tray_ids=["T"], quantity=40, destination="f1")],
    )
    event(state, "dispatch", 8, shipment_id="A", **load)
    event(state, "receive", 9, shipment_id="A", quantity=20)
    refused(state, "tray_in_transit", "dispatch", 9, shipment_id="B", **load)
    body = measurements.TrayReturn(tray_id="T", condition="intact", evidence_ref="check")
    with pytest.raises(ValueError, match="tray_in_transit"):
        measurements.apply(state, "tray_return", body, "stock", START + timedelta(days=10))
    event(state, "receive", 10, shipment_id="A", quantity=20)
    measurements.apply(state, "tray_return", body, "stock", START + timedelta(days=11))
    assert state["trays"]["T"]["status"] == "dirty"


def test_rejected_return_requires_review_and_a_new_release_before_reshipment():
    from test_nursery_economics import close, pay, post, sell

    from shared.nursery import economics as ec

    state = batch()
    event(state, "germinate", 6, quantity=100, uniform=100)
    event(state, "release", 7, actor="supervisor", quantity=100)
    event(state, "dispatch", 8, shipment_id="sh", vehicle_ref="V1", quantity=100)
    event(
        state,
        "receive",
        9,
        shipment_id="sh",
        quantity=90,
        rejected=10,
        damaged=0,
        returned=10,
        rejection_reason="wrong_destination",
    )
    pay(state)
    sell(state, 90)
    with pytest.raises(ValueError, match="rejection_disposition_pending"):
        close(state)
    assert ec.metrics(state)["pending_rejections"] == 10
    settlement = dict(
        shipment_id="sh",
        receipt_ref="receive-9",
        discarded=0,
        restocked=10,
        reason="healthy_return",
    )
    refused(state, "independent_review", "resolve_rejection", 10, **settlement)
    refused(
        state,
        "resolution_mismatch",
        "resolve_rejection",
        10,
        actor="qc",
        **dict(settlement, restocked=9),
    )
    event(state, "resolve_rejection", 10, actor="qc", **settlement)
    refused(state, "unresolved_rejection", "resolve_rejection", 11, actor="qc", **settlement)
    assert state["available"] == 10 and state["rejected"] == state["released"] == 0
    assert state["shipments"]["sh"]["receipts"]["receive-9"]["returned"] == 10
    refused(
        state, "release_required", "dispatch", 11, shipment_id="new", vehicle_ref="V2", quantity=10
    )
    event(state, "release", 11, actor="supervisor", quantity=10)
    event(state, "dispatch", 12, shipment_id="new", vehicle_ref="V2", quantity=10)
    event(state, "receive", 13, shipment_id="new", quantity=10)

    post(state, "free", source_ref="gift", quantity=10)
    close(state)
    assert ec.metrics(state)["seedling_loss"] == 0


def test_rejection_resolves_only_the_original_receipt_and_keeps_damage_out_of_stock():
    state = ready()
    event(state, "dispatch", 8, shipment_id="sh", vehicle_ref="V1", quantity=85)
    event(
        state,
        "receive",
        9,
        shipment_id="sh",
        quantity=75,
        rejected=10,
        damaged=3,
        returned=7,
        rejection_reason="mixed",
    )
    row = dict(
        shipment_id="sh", receipt_ref="receive-9", discarded=2, restocked=8, reason="reviewed"
    )
    refused(state, "restock_exceeds_returns", "resolve_rejection", 10, actor="qc", **row)
    event(state, "resolve_rejection", 10, actor="qc", **dict(row, discarded=4, restocked=6))
    assert state["rejection_loss"] == state["rejected"] == 4
    assert state["available"] == 6


def test_replacement_and_corrected_census_follow_activity_day():
    state = delivered()
    a = dict(shipment_id="sh", field_id="F", season_id="S", planting_id="A")
    event(state, "transplant", 10, quantity=70, **a)
    state["plantings"]["A"]["performed_on"] = (START + timedelta(days=10)).date().isoformat()
    event(state, "census", 11, planting_id="A", quantity=64)
    event(state, "transplant", 13, quantity=5, **dict(a, planting_id="B", replacement_for="A"))
    row = state["plantings"]["B"]
    row["performed_on"] = (START + timedelta(days=10)).date().isoformat()
    with pytest.raises(ValueError, match="replacement_before_census"):
        life.validate_planting_dates(state, "sh", (START + timedelta(days=13)).date())
    row["performed_on"] = (START + timedelta(days=12)).date().isoformat()
    life.validate_planting_dates(state, "sh", (START + timedelta(days=13)).date())
    correction = dict(planting_id="A", quantity=65, supersedes_ref="census-11")
    refused(state, "conflicts_with_replacements", "census", 14, **correction)
    event(state, "census", 14, **correction, observed_at=(START + timedelta(days=11)).isoformat())


def test_restocked_plants_wait_for_a_new_release_even_beside_released_ones():
    state = ready()
    event(state, "dispatch", 8, shipment_id="sh", vehicle_ref="V", quantity=40)
    event(state, "receive", 9, shipment_id="sh", quantity=30, rejected=10, rejection_reason="mixed")
    assert state["released"] == 45
    settled = dict(
        shipment_id="sh", receipt_ref="receive-9", restocked=10, discarded=0, reason="healthy"
    )
    event(state, "resolve_rejection", 10, actor="qc", **settled)
    assert state["available"] == 55 and state["released"] == 0


def test_whoever_last_counted_a_loss_does_not_release_the_rest():
    state = ready()
    event(state, "loss", 8, actor="Counter", quantity=5, reason="mortality")
    refused(state, "independent_review", "release", 9, actor="Counter", quantity=80)
    event(state, "release", 9, actor="supervisor", quantity=80)


def test_a_sample_never_becomes_the_survival_of_the_whole_planting():
    state = delivered()
    scope = dict(shipment_id="sh", field_id="F", season_id="S")
    event(state, "transplant", 10, quantity=60, planting_id="P", **scope)
    row = dict(planting_id="P", method="sample")
    refused(state, "sample_requires_unobserved", "census", 12, quantity=60, **row)
    event(state, "census", 12, quantity=55, missing=5, **row)
    assert state["established"] is state["field_lost"] is None


def _planted():
    """Two plantings of one shipment, both counted, as their activities record them."""
    state = delivered()
    scope = dict(shipment_id="sh", field_id="F", season_id="S")
    for name, quantity in (("A", 50), ("B", 30)):
        event(state, "transplant", 10, quantity=quantity, planting_id=name, **scope)
        day = (START + timedelta(days=10)).date().isoformat()
        state["plantings"][name].update(performed_on=day, activity_version=1)
    for name, alive in (("A", 45), ("B", 28)):
        event(state, "census", 14, planting_id=name, quantity=alive, evidence_ref=f"count-{name}")
    assert (state["planted"], state["established"], state["field_lost"]) == (80, 73, 7)
    return state


def adopt(state, record, day=15, planting="A"):
    body = life.ReconcilePlanting(planting_id=planting, evidence_ref="corrected")
    life.apply(state, "reconcile_planting", body, "op", START + timedelta(days=day), record)


def recorded(quantity=50, day=10):
    on = (START + timedelta(days=day)).date().isoformat()
    return {"quantity": quantity, "performed_on": on, "activity_version": 2}


def test_a_corrected_count_moves_the_totals_and_asks_for_a_new_census():
    state = _planted()
    before = deepcopy(state)
    for record, error in (
        (recorded(), "planting_evidence_unchanged"),
        (recorded(56), "planting_exceeds_accepted"),
    ):
        with pytest.raises(ValueError, match=error):
            adopt(state, record)
        assert state == before
    with pytest.raises(ValueError, match="planting_unknown"):
        adopt(state, recorded(40), planting="Z")
    adopt(state, recorded(55))
    row = state["plantings"]["A"]
    assert (state["planted"], state["shipments"]["sh"]["planted"], row["quantity"]) == (85, 85, 55)
    assert state["established"] is row["established"] is None
    assert row["corrections"][0]["quantity"] == 50 and row["census_ref"] == "count-A"
    event(state, "census", 16, planting_id="A", quantity=52, supersedes_ref="count-A")
    assert (state["established"], state["field_lost"]) == (80, 5)


def test_a_moved_day_keeps_the_count_only_while_it_still_follows_the_planting():
    state = _planted()
    adopt(state, recorded(day=12))
    assert state["established"] == 73 and state["plantings"]["A"]["activity_version"] == 2
    assert state["plantings"]["A"]["census_age_days"] == 2
    adopt(state, recorded(day=15), day=16)
    assert state["established"] is None and state["planted"] == 80


def test_a_cancelled_planting_leaves_the_totals_and_can_come_back():
    state = _planted()
    adopt(state, None)
    row = state["plantings"]["A"]
    assert row["withdrawn"] and row["quantity"] == 0
    assert (state["planted"], state["established"], state["field_lost"]) == (30, 28, 2)
    refused(state, "planting_withdrawn", "census", 16, planting_id="A", quantity=0)
    life.validate_planting_dates(state, "sh", (START + timedelta(days=16)).date())
    with pytest.raises(ValueError, match="planting_evidence_unchanged"):
        adopt(state, None)
    adopt(state, recorded(), day=17)
    assert not row["withdrawn"] and state["planted"] == 80 and state["established"] is None


def test_a_planting_others_replaced_plants_in_is_not_changed_under_them():
    state = _planted()
    scope = dict(shipment_id="sh", field_id="F", season_id="S")
    event(state, "transplant", 15, quantity=5, planting_id="R", replacement_for="A", **scope)
    for record in (recorded(55), None):
        with pytest.raises(ValueError, match="replacement_depends_on_planting"):
            adopt(state, record, day=16)
    # The replacement itself is corrected, and its places in the first planting follow it.
    day = (START + timedelta(days=15)).date().isoformat()
    state["plantings"]["R"]["performed_on"] = day
    now = {"quantity": 3, "performed_on": day, "activity_version": 2}
    adopt(state, now, day=16, planting="R")
    first = state["plantings"]["A"]
    assert (first["replaced"], state["planted"]) == (3, 83)
    # Five of the first planting's places are empty, not six.
    with pytest.raises(ValueError, match="replacement_exceeds_vacancies"):
        adopt(state, {**now, "quantity": 6}, day=16, planting="R")
    assert (first["replaced"], state["planted"]) == (3, 83)
    adopt(state, {**now, "quantity": 5}, day=16, planting="R")
    assert (first["replaced"], state["planted"]) == (5, 85)
    adopt(state, None, day=16, planting="R")
    assert (first["replaced"], state["planted"]) == (0, 80)
    # Nobody's plants stand in it now, so the first planting can be corrected again.
    adopt(state, recorded(55), day=17)
    assert (first["quantity"], state["planted"]) == (55, 85)
    # Its new count is not known yet, so nobody can say how many places the replacement had.
    state["shipments"]["sh"]["accepted"] += 5
    with pytest.raises(ValueError, match="replacement_requires_census"):
        adopt(state, now, day=17, planting="R")


def test_days_are_the_farms_own_and_an_unknown_zone_stays_utc():
    late = datetime(2026, 12, 1, 22, 30, tzinfo=UTC)
    assert life.local_day({"timezone": "Asia/Aden"}, late).day == 2
    for zone in (None, "", "Nowhere/Else", "../etc"):
        assert life.local_day({"timezone": zone}, late).day == 1
    state = {"tenant_id": "o", "farm_id": "f", "batch_id": "B", "timezone": "Asia/Aden"}
    sow = life.Sow(**{**SOW, "certificate_expiry": "2026-12-01"})
    with pytest.raises(ValueError, match="certificate"):
        life.apply(state, "sow", sow, "op", late)
    life.apply(state, "sow", sow, "op", late - timedelta(hours=2))


def test_a_receipt_typed_later_keeps_the_day_the_plants_arrived():
    state = ready()
    event(state, "dispatch", 8, shipment_id="sh", vehicle_ref="V", quantity=85)

    def day(number):
        return (START + timedelta(days=number)).date().isoformat()

    for wrong in (7, 12):
        refused(
            state,
            "invalid_arrival_day",
            "receive",
            11,
            shipment_id="sh",
            quantity=85,
            arrived_on=day(wrong),
        )
    event(state, "receive", 11, shipment_id="sh", quantity=85, arrived_on=day(9))
    scope = dict(shipment_id="sh", field_id="F", season_id="S")
    event(state, "transplant", 11, quantity=60, planting_id="P", **scope)
    state["plantings"]["P"]["performed_on"] = day(9)
    life.validate_planting_dates(state, "sh", (START + timedelta(days=11)).date())
    state["plantings"]["P"]["performed_on"] = day(8)
    with pytest.raises(ValueError, match="planting_date_mismatch"):
        life.validate_planting_dates(state, "sh", (START + timedelta(days=11)).date())


def test_a_time_no_calendar_holds_is_refused_by_name():
    state = batch()
    refused(
        state,
        "invalid_observation_time",
        "germinate",
        6,
        quantity=90,
        uniform=90,
        observed_at="0001-01-01T00:00:00+14:00",
    )


def test_damage_is_open_until_the_batch_that_reported_it_repairs_it():
    from shared.nursery.commands import farm_defects

    def at(hour):
        return START + timedelta(hours=hour)

    def row(damaged, repaired=None, task="net"):
        return {"task": task, "damaged": damaged, "repaired": repaired}

    checked = {"maintenance": {"net": {"complete": {"at": at(5).isoformat()}}}}
    assert not farm_defects([row(None, at(1))], {})
    assert not farm_defects([row(at(1), at(2))], checked)
    for rows in ([row(at(1))], [row(at(1), at(2)), row(at(1))], [row(at(3), at(2))]):
        assert farm_defects(rows, checked)
    assert farm_defects([row(at(1), at(5))], checked)  # the check must follow the repair
    assert farm_defects([row(at(1), at(2), "door")], checked)
    released = {**checked, "released": 9, "released_at": at(1).isoformat()}
    assert not farm_defects([row(at(1), at(2))], released) and released["released"] == 0


def test_a_hold_leaves_nothing_released():
    state = ready()
    assert state["released"] == 85
    event(state, "hold", 8, reason="disease")
    assert (state["released"], state["available"]) == (0, 85)


def test_a_hold_is_lifted_only_on_a_new_check_and_ships_nothing_by_itself():
    state = ready()
    event(state, "hold", 8, reason="disease")
    for old in ("hold-8", "release-7"):
        refused(state, "new_inspection", "clear_hold", 9, actor="qc", evidence_ref=old)
    event(state, "clear_hold", 9, actor="qc")
    van = dict(shipment_id="sh", vehicle_ref="V", quantity=1)
    refused(state, "release_required", "dispatch", 10, **van)
    refused(
        state, "new_inspection", "release", 10, actor="qc", quantity=85, evidence_ref="clear_hold-9"
    )
    event(state, "release", 10, actor="qc", quantity=85)
    event(state, "dispatch", 10, **van)


def test_no_more_seedlings_emerge_than_seeds_were_sown():
    state = batch()
    refused(state, "impossible_germination", "germinate", 6, quantity=101, uniform=100)
    event(state, "germinate", 6, quantity=100, uniform=100)


@pytest.mark.parametrize(
    "typed,planted,counted",
    [
        (12, 10, timedelta(days=9)),  # typed two days late: the count is before the planting's day
        (10, 10, timedelta(days=10, hours=-1)),  # on the planting's day, an hour too early
    ],
)
def test_plants_are_not_counted_before_they_were_planted(typed, planted, counted):
    state = delivered()
    scope = dict(shipment_id="sh", field_id="F", season_id="S", planting_id="A")
    event(state, "transplant", typed, quantity=60, **scope)
    day = (START + timedelta(days=planted)).date().isoformat()
    state["plantings"]["A"]["performed_on"] = day
    row = dict(planting_id="A", quantity=55)
    refused(
        state,
        "census_requires_earlier_planting",
        "census",
        14,
        **row,
        observed_at=(START + counted).isoformat(),
    )
    after = (START + timedelta(days=planted, hours=1)).isoformat()
    event(state, "census", 14, **row, observed_at=after)
    assert state["established"] == 55


def test_a_planting_dated_tomorrow_is_refused_until_tomorrow():
    state = delivered()
    scope = dict(shipment_id="sh", field_id="F", season_id="S", planting_id="A")
    event(state, "transplant", 10, quantity=60, **scope)
    today = (START + timedelta(days=10)).date()
    tomorrow = today + timedelta(days=1)
    state["plantings"]["A"]["performed_on"] = tomorrow.isoformat()
    with pytest.raises(ValueError, match="planting_date_mismatch"):
        life.validate_planting_dates(state, "sh", today)
    life.validate_planting_dates(state, "sh", tomorrow)


@pytest.mark.parametrize("known", [{}, {"purity_pct": 99}, {"germination_pct": 90}])
def test_a_seed_source_with_a_missing_figure_is_said_to_be_incomplete(monkeypatch, known):
    monkeypatch.syspath_prepend(
        str(Path(__file__).resolve().parents[1] / "services/sahool-platform")
    )
    from api.seed_and_practices import evaluate_seed_source

    def incomplete(**figures):
        flags = evaluate_seed_source(True, **figures)["flags_ar"]
        return "التقييم غير مكتمل. يلزم تسجيل النقاوة والإنبات معاً." in flags

    assert incomplete(**known)
    assert not incomplete(purity_pct=99, germination_pct=90)
