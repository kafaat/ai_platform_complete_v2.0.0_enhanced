"""WAT-11 writer rules (api.canonical_well_capability); the HTTP path is measured live in
tests_v9/test_water_quality_writer_live_pg.py."""

import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal

import pytest
from api import canonical_well_capability as wq
from pydantic import ValidationError

pytestmark = pytest.mark.unit
NOW = datetime(2026, 12, 22, 9, 0, tzinfo=UTC)


def _req(**kw):
    kw.setdefault("sampled_at", NOW - timedelta(days=2))
    return wq.WaterQualitySampleRequest(**kw)


def test_sar_follows_its_definition_in_meq_per_litre():
    # Na 10, Ca 3, Mg 5 → 10 / sqrt(4) = 5
    assert wq.sar_from_ions(Decimal(10), Decimal(3), Decimal(5)) == Decimal(5)
    assert wq.sar_from_ions(Decimal(1), Decimal(0), Decimal(0)) is None


def test_a_sample_must_observe_something_and_not_be_in_the_future():
    assert wq.water_quality_sample_problem(_req(), NOW) == "water_quality_no_observation"
    late = _req(ec_ds_m=Decimal("1.2"), sampled_at=NOW + timedelta(minutes=6))
    assert wq.water_quality_sample_problem(late, NOW) == "water_quality_sampled_in_future"
    assert wq.water_quality_sample_problem(_req(ec_ds_m=Decimal("1.2")), NOW) is None


@pytest.mark.parametrize("quality", ["field_validated", "certified"])
def test_a_decision_grade_sample_needs_a_laboratory_and_a_report(quality):
    bare = _req(ec_ds_m=Decimal("1.2"), quality=quality)
    assert (
        wq.water_quality_sample_problem(bare, NOW)
        == "water_quality_decision_grade_needs_laboratory_report"
    )
    no_report = _req(ec_ds_m=Decimal("1.2"), quality=quality, laboratory="Lab A")
    assert wq.water_quality_sample_problem(no_report, NOW) is not None
    full = _req(ec_ds_m=Decimal("1.2"), quality=quality, laboratory="Lab A", report_ref="R-1")
    assert wq.water_quality_sample_problem(full, NOW) is None
    # estimated and measured samples never reach a decision, so they need neither
    assert (
        wq.water_quality_sample_problem(_req(ec_ds_m=Decimal("1.2"), quality="estimated"), NOW)
        is None
    )


def test_a_sar_that_contradicts_the_ions_is_refused_within_rounding():
    ions = {"sodium_meq_l": Decimal(10), "calcium_meq_l": Decimal(3), "magnesium_meq_l": Decimal(5)}
    assert (
        wq.water_quality_sample_problem(_req(sar=Decimal("5.04"), **ions), NOW) is None
    )  # rounding
    assert wq.water_quality_sample_problem(_req(sar=Decimal("6"), **ions), NOW) == (
        "water_quality_sar_contradicts_ions"
    )
    zero_divalent = {**ions, "calcium_meq_l": Decimal(0), "magnesium_meq_l": Decimal(0)}
    assert wq.water_quality_sample_problem(_req(sar=Decimal(5), **zero_divalent), NOW) == (
        "water_quality_sar_undefined_for_ions"
    )
    # Partial ions are recorded as observed; SAR is not checked against what is unknown.
    assert (
        wq.water_quality_sample_problem(_req(sar=Decimal(9), sodium_meq_l=Decimal(10)), NOW) is None
    )


@pytest.mark.parametrize(
    "field,value",
    [("ec_ds_m", "-1"), ("ph", "14.5"), ("sodium_meq_l", "NaN"), ("sar", "Infinity")],
)
def test_values_outside_their_physical_range_are_rejected(field, value):
    with pytest.raises(ValidationError):
        _req(**{field: Decimal(value)})


def test_naive_times_and_unknown_fields_are_rejected():
    with pytest.raises(ValidationError):
        wq.WaterQualitySampleRequest(sampled_at=datetime(2026, 12, 1), ec_ds_m=Decimal(1))
    with pytest.raises(ValidationError):
        _req(ec_ds_m=Decimal(1), potassium_meq_l=Decimal(1))


def test_only_observed_columns_are_written_and_zero_is_observed():
    req = _req(ec_ds_m=Decimal(0), sodium_meq_l=Decimal("2.5"))
    columns = wq.water_quality_observed_columns(req)
    assert columns == ["ec_ds_m", "sodium_meq_l"]
    sql = wq.water_quality_insert_sql(columns)
    assert "calcium_meq_l" not in sql and "sar" not in sql
    assert sql.count("$") == 8


def test_evidence_names_the_recorder_and_the_decision_grade_approver():
    measured = wq.water_quality_evidence(_req(ec_ds_m=Decimal(1), report_ref="R-9"), "u1")
    assert measured == {
        "writer": "wat11_water_quality_samples",
        "recorded_by": "u1",
        "report_ref": "R-9",
    }
    certified = wq.water_quality_evidence(
        _req(ec_ds_m=Decimal(1), quality="certified", laboratory="L", report_ref="R"), "u2"
    )
    assert certified["decision_grade_approved_by"] == "u2"


def test_the_decision_grade_labels_are_the_ones_the_salinity_gate_accepts():
    storable = {"estimated", "measured", "field_validated", "certified"}  # v170 CHECK
    assert wq.WQ_DECISION_GRADE_QUALITIES == wq.DECISION_GRADE_SAMPLE_QUALITIES & storable


def test_the_sar_tolerance_is_the_larger_of_a_tenth_and_five_percent():
    ions = {"sodium_meq_l": Decimal(10), "calcium_meq_l": Decimal(3), "magnesium_meq_l": Decimal(5)}
    # computed SAR 5.0: tolerance max(0.1, 0.25) = 0.25
    assert wq.water_quality_sample_problem(_req(sar=Decimal("5.25"), **ions), NOW) is None
    assert wq.water_quality_sample_problem(_req(sar=Decimal("5.26"), **ions), NOW) == (
        "water_quality_sar_contradicts_ions"
    )
    # computed SAR 1.0 (Na 1, Ca 1, Mg 1): the absolute floor 0.1 applies
    small = {"sodium_meq_l": Decimal(1), "calcium_meq_l": Decimal(1), "magnesium_meq_l": Decimal(1)}
    assert wq.water_quality_sample_problem(_req(sar=Decimal("1.1"), **small), NOW) is None
    assert wq.water_quality_sample_problem(_req(sar=Decimal("1.11"), **small), NOW) == (
        "water_quality_sar_contradicts_ions"
    )


def test_an_implausibly_old_sample_date_is_refused():
    old = _req(ec_ds_m=Decimal(1), sampled_at=datetime(1, 1, 1, tzinfo=UTC))
    assert wq.water_quality_sample_problem(old, NOW) == "water_quality_sampled_at_implausible"


# ── DECISION-02: approval by risk (docs/adr/ADR-0045) ───────────────────────────────────────
LIMIT = Decimal(3)


def _certified(ec="1.8", **kw):
    kw.setdefault("laboratory", "Lab A")
    kw.setdefault("report_ref", "R-1")
    return _req(ec_ds_m=Decimal(ec), quality="certified", **kw)


def _risk(req, limit=LIMIT, blocked=False):
    return wq.water_quality_risk_reasons(req, maximum_ec_ds_m=limit, source_hazard_blocked=blocked)


def test_a_periodic_result_within_the_limit_needs_one_specialist():
    assert _risk(_certified("1.8")) == []
    assert _risk(_certified("3")) == []  # at the limit: the gate blocks only above it
    req = _certified("1.8")
    assert wq.water_quality_stored_quality(req, []) == "certified"
    assert wq.water_quality_evidence(req, "u1", [])["decision_grade_approved_by"] == "u1"


def test_a_result_outside_the_limit_waits_for_a_second_specialist():
    req = _certified("3.01")
    reasons = _risk(req)
    assert reasons == [wq.WQ_RISK_OUTSIDE_LIMITS]
    assert wq.water_quality_stored_quality(req, reasons) == "measured"
    evidence = wq.water_quality_evidence(req, "u1", reasons)
    assert evidence["pending_second_approval"] is True
    assert evidence["proposed_quality"] == "certified"
    assert evidence["first_approver"] == "u1"
    assert evidence["risk_reasons"] == reasons
    assert "decision_grade_approved_by" not in evidence


def test_an_in_limit_result_on_a_blocked_source_is_the_lifting_of_a_ban():
    assert _risk(_certified("1.0"), blocked=True) == [wq.WQ_RISK_LIFTS_BLOCK]
    # without EC it lifts nothing: the gate still blocks on the missing EC
    no_ec = _req(ph=Decimal(7), quality="certified", laboratory="L", report_ref="R")
    assert _risk(no_ec, blocked=True) == []


def test_a_correction_of_an_approved_result_needs_two_and_must_be_decision_grade():
    target = uuid.uuid4()
    req = _certified("1.2", corrects_sample_id=target)
    assert _risk(req) == [wq.WQ_RISK_CORRECTION]
    assert wq.water_quality_evidence(req, "u1", _risk(req))["corrects_sample_id"] == str(target)
    worse = _certified("5", corrects_sample_id=target)
    assert _risk(worse) == [wq.WQ_RISK_CORRECTION, wq.WQ_RISK_OUTSIDE_LIMITS]
    measured = _req(ec_ds_m=Decimal(1), corrects_sample_id=target)
    assert (
        wq.water_quality_sample_problem(measured, NOW)
        == "water_quality_correction_must_be_decision_grade"
    )


def test_samples_that_decide_nothing_and_sources_without_a_limit_need_one_person():
    assert _risk(_req(ec_ds_m=Decimal(9))) == []  # measured: recorded, never decides
    assert _risk(_certified("9"), limit=None) == []


def test_an_approval_carries_only_the_pending_sample_id():
    pending = uuid.uuid4()
    approval = wq.WaterQualitySampleRequest(approves_sample_id=pending)
    assert wq.water_quality_sample_problem(approval, NOW) is None
    for extra in (
        {"ec_ds_m": Decimal(1)},
        {"quality": "certified"},
        {"sampled_at": NOW},
        {"report_ref": "R"},
    ):
        req = wq.WaterQualitySampleRequest(approves_sample_id=pending, **extra)
        assert (
            wq.water_quality_sample_problem(req, NOW) == "water_quality_approval_carries_no_values"
        )
    # a sample, unlike an approval, needs its time
    assert (
        wq.water_quality_sample_problem(wq.WaterQualitySampleRequest(ec_ds_m=Decimal(1)), NOW)
        == "water_quality_sampled_at_required"
    )


def _pending(first="u1", recorder=None):
    return {
        "writer": "wat11_water_quality_samples",
        "recorded_by": recorder or first,
        "pending_second_approval": True,
        "proposed_quality": "certified",
        "first_approver": first,
        "risk_reasons": [wq.WQ_RISK_OUTSIDE_LIMITS],
        "report_ref": "R-1",
    }


def test_the_second_approver_must_be_another_user():
    assert wq.water_quality_approval_problem(_pending("u1"), "u2") is None
    same = (403, "water_quality_second_approver_must_differ")
    assert wq.water_quality_approval_problem(_pending("u1"), "u1") == same
    assert wq.water_quality_approval_problem(_pending("u1", recorder="u3"), "u3") == same


def test_only_a_pending_sample_can_be_approved():
    not_pending = (409, "water_quality_sample_not_pending")
    assert wq.water_quality_approval_problem({"recorded_by": "u1"}, "u2") == not_pending
    bad = {**_pending(), "proposed_quality": "measured"}
    assert wq.water_quality_approval_problem(bad, "u2") == not_pending
    assert wq.water_quality_approval_problem({**_pending(), "first_approver": None}, "u2") == (
        not_pending
    )


def test_the_approval_names_both_specialists_and_the_pending_sample():
    pending = {**_pending("u1"), "corrects_sample_id": "c-1"}
    evidence = wq.water_quality_approval_evidence("p-1", pending, "u2")
    assert evidence == {
        "writer": "wat11_water_quality_samples",
        "recorded_by": "u2",
        "approves_sample_id": "p-1",
        "first_approver": "u1",
        "second_approver": "u2",
        "risk_reasons": [wq.WQ_RISK_OUTSIDE_LIMITS],
        "report_ref": "R-1",
        "corrects_sample_id": "c-1",
    }


def test_the_approval_copies_only_observation_columns():
    sql = wq.water_quality_approval_insert_sql(["ec_ds_m", "sodium_meq_l"])
    assert "SELECT tenant_id, water_source_id, sampled_at, $2, laboratory, $3::jsonb" in sql
    assert sql.count("$") == 3
    with pytest.raises(ValueError):
        wq.water_quality_approval_insert_sql(["ec_ds_m); DROP TABLE x; --"])


def test_the_lock_is_per_tenant_and_source():
    a = wq.water_quality_lock_key("t1", "s1")
    assert a == wq.water_quality_lock_key("t1", "s1")
    assert a != wq.water_quality_lock_key("t2", "s1") and a != wq.water_quality_lock_key("t1", "s2")
    assert -(2**63) <= a < 2**63


def test_the_lock_key_and_the_people_ignore_how_an_id_is_spelled():
    """B2 of the review at 9a111992: an upper-case source id took another lock."""
    tenant, source, person = (str(uuid.uuid4()) for _ in range(3))
    for spell in (str.upper, "{{{}}}".format, "urn:uuid:{}".format, lambda u: u.replace("-", "")):
        assert wq.water_quality_lock_key(spell(tenant), spell(source)) == (
            wq.water_quality_lock_key(tenant, source)
        )
        assert wq.water_quality_approval_problem(_pending(person), spell(person)) == (
            403,
            "water_quality_second_approver_must_differ",
        )
    assert wq.water_quality_id(" u1 ") == "u1" and wq.water_quality_id(None) == ""


def test_a_nul_character_is_refused_before_the_database():
    for kw in ({"laboratory": "a\x00"}, {"report_ref": "\x00"}):
        assert wq.water_quality_sample_problem(_req(ec_ds_m=Decimal(1), **kw), NOW) == (
            "water_quality_text_has_nul"
        )
    reject = wq.WaterQualitySampleRequest(rejects_sample_id=uuid.uuid4(), reason="a\x00b")
    assert wq.water_quality_sample_problem(reject, NOW) == "water_quality_text_has_nul"


def test_a_pending_hazard_blocks_the_gate_without_the_second_approval():
    clear_sample = {
        "ec_ds_m": 1.0,
        "sampled_at": (NOW - timedelta(days=3)).isoformat(),
        "quality": "certified",
    }
    kwargs = {
        "maximum_allowed_ec_ds_m": 3.0,
        "water_quality": clear_sample,
        "now": NOW,
        "require_decision_grade": True,
    }
    assert wq.evaluate_water_salinity_gate(**kwargs)["status"] == "clear"
    verdict = wq.evaluate_water_salinity_gate(**kwargs, pending_hazard_present=True)
    assert verdict["status"] == "blocked"
    assert verdict["blocking_reasons"] == [wq.WATER_QUALITY_HAZARD_PENDING_APPROVAL]
    # no decision-grade sample at all: still blocked, and the hazard is named
    none = wq.evaluate_water_salinity_gate(
        maximum_allowed_ec_ds_m=3.0,
        water_quality=None,
        now=NOW,
        require_decision_grade=True,
        non_decision_grade_sample_present=True,
        pending_hazard_present=True,
    )
    assert wq.WATER_QUALITY_HAZARD_PENDING_APPROVAL in none["blocking_reasons"]


def test_the_reader_fails_closed_on_a_row_without_the_pending_hazard_column():
    from api.irrigation_source_binding import pending_hazard_from_row

    assert pending_hazard_from_row({}) is True
    assert pending_hazard_from_row({"pending_hazard_present": None}) is True
    assert pending_hazard_from_row({"pending_hazard_present": True}) is True
    assert pending_hazard_from_row({"pending_hazard_present": False}) is False


def test_the_reader_and_the_writer_share_one_state_query():
    """B1 of the review at 9a111992: which samples count was copied into six queries, and five
    missed that a rejected correction corrects nothing. There is one definition now."""
    from api.irrigation_source_binding import ACTIVE_BINDINGS_SQL

    limit = "s.maximum_allowed_ec_ds_m"
    assert wq.wq_source_state_sql("a.tenant_id", "a.water_source_id", limit) in ACTIVE_BINDINGS_SQL
    assert wq.wq_source_state_sql("s.tenant_id", "s.id", limit) in wq.WQ_SOURCE_STATE_SQL
    assert wq.wq_source_state_sql("t.tenant_id", "t.water_source_id", limit) in (
        wq.WQ_REJECTION_TARGET_SQL
    )
    for sql in (
        ACTIVE_BINDINGS_SQL,
        wq.WQ_SOURCE_STATE_SQL,
        wq.WQ_REJECTION_TARGET_SQL,
        wq.WQ_CORRECTION_TARGET_SQL,
    ):
        assert sql.count("'corrects_sample_id'") == 1 and sql.count("'second_rejecter'") == 1
    for name in ("pending", "unvalidated", "late"):
        assert f"state.{name}_hazard AS {name}_hazard_present" in ACTIVE_BINDINGS_SQL


def test_an_unvalidated_reading_above_the_limit_blocks_the_gate():
    clear_sample = {
        "ec_ds_m": 1.0,
        "sampled_at": (NOW - timedelta(days=3)).isoformat(),
        "quality": "certified",
    }
    verdict = wq.evaluate_water_salinity_gate(
        maximum_allowed_ec_ds_m=3.0,
        water_quality=clear_sample,
        now=NOW,
        require_decision_grade=True,
        unvalidated_hazard_present=True,
    )
    assert verdict["status"] == "blocked"
    assert verdict["blocking_reasons"] == [wq.WATER_QUALITY_UNVALIDATED_HAZARD]


def test_the_writer_state_leaves_out_readings_and_a_missing_column_fails_closed():
    from api.irrigation_source_binding import pending_hazard_from_row

    # the writer's lift classification counts only specialists' results
    outer = wq.WQ_SOURCE_STATE_SQL.split("CROSS JOIN LATERAL")[0]
    assert "unvalidated" not in outer and "state.latest_above OR state.pending_hazard" in outer
    assert pending_hazard_from_row({}, "unvalidated_hazard_present") is True
    assert (
        pending_hazard_from_row({"unvalidated_hazard_present": False}, "unvalidated_hazard_present")
        is False
    )


def test_equal_times_resolve_to_the_highest_ec_and_a_late_result_blocks():
    assert wq.WQ_EVIDENCE_ORDER_SQL == "j.sampled_at DESC, j.ec_ds_m DESC, j.id ASC"
    verdict = wq.evaluate_water_salinity_gate(
        maximum_allowed_ec_ds_m=3.0,
        water_quality={"ec_ds_m": 1.0, "sampled_at": NOW.isoformat(), "quality": "certified"},
        now=NOW,
        require_decision_grade=True,
        late_hazard_present=True,
    )
    assert verdict["blocking_reasons"] == [wq.WATER_QUALITY_LATE_RESULT_UNRECONCILED]


def test_writes_are_ordered_by_a_stamp_taken_at_insert_not_by_the_transaction_start():
    """N2: created_at is the transaction start; the writer stamps recorded_at with
    clock_timestamp() at insert, and the hazards compare that."""
    assert wq.WQ_RECORDED_AT_SQL == "jsonb_build_object('recorded_at', clock_timestamp())"
    assert f"$6::jsonb || {wq.WQ_RECORDED_AT_SQL}" in wq.water_quality_insert_sql(["ec_ds_m"])
    assert f"$3::jsonb || {wq.WQ_RECORDED_AT_SQL}" in wq.water_quality_approval_insert_sql(
        ["ec_ds_m"]
    )
    assert wq.wq_recorded_sql("r") == (
        "COALESCE((r.evidence->>'recorded_at')::timestamptz, r.created_at)"
    )


# ── Owner decisions of 2026-12-23: rejection of late results, stop-abuse review ─────────────


def test_a_rejection_carries_only_its_target_and_a_reason():
    target = uuid.uuid4()
    ok = wq.WaterQualitySampleRequest(rejects_sample_id=target, reason="lab mislabelled vial")
    assert wq.water_quality_sample_problem(ok, NOW) is None
    for bad, error in (
        ({}, "water_quality_rejection_needs_reason"),
        ({"reason": "   "}, "water_quality_rejection_needs_reason"),
        ({"reason": "x", "ec_ds_m": Decimal(1)}, "water_quality_rejection_carries_no_values"),
        ({"reason": "x", "sampled_at": NOW}, "water_quality_rejection_carries_no_values"),
    ):
        req = wq.WaterQualitySampleRequest(rejects_sample_id=target, **bad)
        assert wq.water_quality_sample_problem(req, NOW) == error, bad
    with pytest.raises(ValidationError):
        wq.WaterQualitySampleRequest(rejects_sample_id=target, reason="x" * 501)
    stray = _req(ec_ds_m=Decimal(1), reason="why")
    assert wq.water_quality_sample_problem(stray, NOW) == "water_quality_reason_only_for_rejection"


def _target(**kw):
    row = {
        "id": "t",
        "water_source_id": "s",
        "quality": "certified",
        "ec_ds_m": Decimal(6),
        "sampled_at": NOW - timedelta(days=3),
        "evidence": {},
        "maximum_allowed_ec_ds_m": Decimal(3),
        "latest_id": "l",
        "latest_sampled_at": NOW - timedelta(days=1),
        "approved": False,
    }
    row.update(kw)
    return row


def test_only_a_late_above_limit_specialist_result_can_be_rejected():
    assert wq.water_quality_rejection_problem(_target(), source_id="s") is None
    not_late = (409, "water_quality_rejection_target_not_late")
    assert wq.water_quality_rejection_problem(_target(latest_id="t"), source_id="s") == not_late
    assert wq.water_quality_rejection_problem(_target(ec_ds_m=Decimal(3)), source_id="s") == (
        not_late
    )
    assert (
        wq.water_quality_rejection_problem(_target(maximum_allowed_ec_ds_m=None), source_id="s")
        == not_late
    )
    assert wq.water_quality_rejection_problem(_target(), source_id="other") == (
        404,
        "water_quality_sample_not_found",
    )
    pending = {"pending_second_approval": True}
    assert (
        wq.water_quality_rejection_problem(
            _target(quality="measured", evidence=pending), source_id="s"
        )
        is None
    )
    # a pending result not older than the latest evidence is a current hazard, not late
    same_time = _target(quality="measured", evidence=pending, sampled_at=NOW - timedelta(days=1))
    assert wq.water_quality_rejection_problem(same_time, source_id="s") == not_late
    approved_pending = _target(quality="measured", evidence=pending, approved=True)
    assert wq.water_quality_rejection_problem(approved_pending, source_id="s") == not_late
    reading = _target(quality="measured")
    assert wq.water_quality_rejection_problem(reading, source_id="s") == not_late
    # an approved result dated after the latest evidence is the coming block, not late
    ahead = _target(sampled_at=NOW + timedelta(minutes=4))
    assert wq.water_quality_rejection_problem(ahead, source_id="s") == not_late


def test_the_stop_review_flag_never_blocks():
    sample = {"ec_ds_m": 1.0, "sampled_at": NOW.isoformat(), "quality": "certified"}
    verdict = wq.evaluate_water_salinity_gate(
        maximum_allowed_ec_ds_m=3.0,
        water_quality=sample,
        now=NOW,
        require_decision_grade=True,
        stop_review_recorders=["u9", "u1"],
    )
    assert verdict["status"] == "clear"
    assert verdict["stop_review_recorders"] == ["u1", "u9"]
    assert (wq.WQ_STOP_REVIEW_MIN_COUNT, wq.WQ_STOP_REVIEW_WINDOW_HOURS) == (3, 24)


@pytest.mark.parametrize("role", ["agronomist", "viewer"])
@pytest.mark.parametrize("hazard", [True, False])
def test_the_daily_route_stops_for_a_flagged_recorder_and_names_it_to_specialists_only(
    monkeypatch, role, hazard
):
    """The review list neither suppresses nor adds a stop, and the stored decision's verdicts
    carry the count, never the ids."""
    import asyncio
    import json
    from types import SimpleNamespace

    from api.routers import irrigation_mpc as route
    from core.canonical_schemas import UserRole

    recorder = str(uuid.uuid4())
    sample = {
        "ec_ds_m": 1.0,
        "sampled_at": (datetime.now(UTC) - timedelta(days=1)).isoformat(),
        "quality": "certified",
    }
    binding = {
        "water_source_id": "s1",
        "priority": 1,
        "mixing_ratio": None,
        "maximum_allowed_ec_ds_m": 3.0,
        "water_quality": sample,
        "non_decision_grade_sample_present": False,
        "pending_hazard_present": False,
        "unvalidated_hazard_present": hazard,
        "late_hazard_present": False,
        "stop_review_recorders": [recorder],
    }

    async def owned(user, field_id):
        return True

    async def bindings(user, field_id):
        return [binding]

    seen = {}

    async def canonical(user, field_id, horizon_days):
        seen["passed_the_gate"] = True
        return {"status": "blocked", "reason": "stop here"}

    monkeypatch.setattr(route, "_field_belongs_to_tenant", owned)
    monkeypatch.setattr(route, "_active_field_source_bindings", bindings)
    monkeypatch.setattr(route, "_source_canonical_water", canonical)
    user = SimpleNamespace(tenant_id="t", role=UserRole(role), is_active=True)
    out = asyncio.run(
        route.irrigation_mpc_recommendation("f", route.RecommendationRequest(), user=user)
    )
    assert ("passed_the_gate" in seen) is not hazard
    if hazard:
        [verdict] = out["source_verdicts"]
        assert verdict["blocking_reasons"] == [wq.WATER_QUALITY_UNVALIDATED_HAZARD]
        assert verdict["stop_review_count"] == 1 and recorder not in json.dumps(verdict)
        named = {"s1": [recorder]} if role == "agronomist" else None
        assert out.get("stop_review_recorders") == named
