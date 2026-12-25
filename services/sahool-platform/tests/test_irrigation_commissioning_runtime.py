import json
from datetime import UTC, datetime, timedelta

import pytest
from api.farm_scope import person_uuid
from api.irrigation_commissioning_runtime import (
    CommissioningCertificateInput,
    CommissioningState,
    CommissioningTest,
    CommissioningTestOutcome,
    authorize_execution,
    build_commissioning_certificate,
    transition_commissioning_state,
)

DIGEST = "a" * 64
REQUIRED = [
    "pump_curve",
    "operating_pressure",
    "actual_flow",
    "pressure_stability",
    "leak_and_pressure_collapse",
    "dry_run_protection",
    "voltage_drop",
    "frequency_stability",
    "essential_sensors",
    "emergency_stop",
    "controller_connectivity",
    "valve_state",
]


def _payload(*, fail=None, degraded=None, modes=None):
    now = datetime(2026, 7, 14, tzinfo=UTC)
    tests = []
    for i, kind in enumerate(REQUIRED):
        outcome = (
            CommissioningTestOutcome.FAIL
            if kind == fail
            else CommissioningTestOutcome.DEGRADED
            if kind == degraded
            else CommissioningTestOutcome.PASS
        )
        tests.append(
            CommissioningTest(
                test_id=f"t{i}",
                test_type=kind,
                outcome=outcome,
                tested_at=now,
                measured={"value": 1.0},
                design={"value": 1.0},
                evidence_digests=[DIGEST],
            )
        )
    return CommissioningCertificateInput(
        certificate_id="cert-1",
        tenant_id="11111111-1111-1111-1111-111111111111",
        field_id="fld-1",
        season_id="season-1",
        system_id="sys-1",
        machine_id="machine-1",
        pump_id="pump-1",
        controller_id="controller-1",
        specification_version="1",
        specification_digest=DIGEST,
        capability_graph_digest="b" * 64,
        commissioning_version=1,
        tested_at=now,
        valid_until=now + timedelta(days=365),
        tests=tests,
        safety_interlocks={
            "emergency_stop": True,
            "dry_run_protection": True,
            "overpressure_protection": True,
            "loss_of_communication_safe_state": True,
            "manual_override": True,
        },
        execution_limits={"max_flow_lps": 80},
        requested_execution_modes=modes or ["supervised", "automated"],
        issued_by="22222222-2222-2222-2222-222222222222",
        reviewed_by="33333333-3333-3333-3333-333333333333",
    )


def test_pass_certificate_allows_automation():
    cert = build_commissioning_certificate(_payload(), now=datetime(2026, 7, 14, tzinfo=UTC))
    assert cert.status == CommissioningState.PASS
    assert "automated" in cert.permitted_execution_modes
    auth = authorize_execution(
        requested_mode="automated",
        certificate=cert,
        now=datetime(2026, 7, 15, tzinfo=UTC),
        decision_approved=True,
        telemetry_fresh=True,
        blocking_alarm=False,
        execution_window_valid=True,
        adapter_capable=True,
    )
    assert auth.execution_allowed is True


def test_missing_or_failed_test_blocks_automation():
    cert = build_commissioning_certificate(
        _payload(fail="emergency_stop"), now=datetime(2026, 7, 14, tzinfo=UTC)
    )
    assert cert.status == CommissioningState.FAIL
    assert "automated" not in cert.permitted_execution_modes
    auth = authorize_execution(
        requested_mode="automated",
        certificate=cert,
        decision_approved=True,
        telemetry_fresh=True,
        blocking_alarm=False,
        execution_window_valid=True,
        adapter_capable=True,
    )
    assert auth.execution_allowed is False


def test_degraded_certificate_does_not_silently_certify_automated_mode():
    cert = build_commissioning_certificate(
        _payload(degraded="pressure_stability"), now=datetime(2026, 7, 14, tzinfo=UTC)
    )
    assert cert.status == CommissioningState.DEGRADED
    assert cert.warnings


def test_manual_mode_remains_available_without_certificate():
    auth = authorize_execution(
        requested_mode="manual_measured",
        certificate=None,
        decision_approved=True,
        telemetry_fresh=False,
        blocking_alarm=False,
        execution_window_valid=True,
        adapter_capable=False,
    )
    assert auth.manual_execution_allowed is True
    assert auth.execution_allowed is True


def test_automated_mode_requires_certificate_adapter_and_fresh_telemetry():
    auth = authorize_execution(
        requested_mode="automated",
        certificate=None,
        decision_approved=True,
        telemetry_fresh=False,
        blocking_alarm=False,
        execution_window_valid=True,
        adapter_capable=False,
    )
    assert auth.execution_allowed is False
    assert "VALID_COMMISSIONING_CERTIFICATE_REQUIRED" in auth.blocking_reasons
    assert "ADAPTER_NOT_CAPABLE" in auth.blocking_reasons
    assert "TELEMETRY_STALE" in auth.blocking_reasons


def test_state_machine_rejects_illegal_transition():
    assert (
        transition_commissioning_state(CommissioningState.DRAFT, CommissioningState.TESTING)
        == CommissioningState.TESTING
    )
    with pytest.raises(ValueError):
        transition_commissioning_state(CommissioningState.DRAFT, CommissioningState.PASS)


def test_digest_is_deterministic():
    a = build_commissioning_certificate(_payload(), now=datetime(2026, 7, 14, tzinfo=UTC))
    b = build_commissioning_certificate(_payload(), now=datetime(2026, 7, 14, tzinfo=UTC))
    assert a.certificate_digest == b.certificate_digest


# ── a valve's flow test and a field's soak (v321, ADR-0060) ──────────────────


def test_the_tested_flow_is_volume_over_time_inside_plausible_limits():
    import random
    from fractions import Fraction

    from api.irrigation_commissioning_runtime import tested_flow_m3_h

    assert tested_flow_m3_h(60.0, 900) == 240
    assert tested_flow_m3_h(60, 900) == 240
    assert float(tested_flow_m3_h(0.1, 60)) == 6.0  # exactly, not 6.000000000000001
    edges = {(1000.0, 3600): 1000, (0.1, 3600): Fraction(1, 10), (2400.0, 86400): 100}
    for (volume, seconds), flow in edges.items():
        assert tested_flow_m3_h(volume, seconds) == flow
    for volume, seconds in (
        (1000.1, 3600),
        (0.0999, 3600),
        (1.0, 59),
        (2400.0, 86401),
        (0.0, 900),
        (-60.0, 900),
        (float("nan"), 900),
        (float("inf"), 900),
        (True, 900),
        ("60", 900),
        (None, 900),
        (60.0, 900.0),
        (60.0, True),
        (60.0, None),
    ):
        assert tested_flow_m3_h(volume, seconds) is None, (volume, seconds)
    rng = random.Random(321)
    kept = 0
    for _ in range(20_000):
        volume, seconds = round(10 ** rng.uniform(-4, 5), 4), rng.randint(1, 100_000)
        flow = tested_flow_m3_h(volume, seconds)
        naive = volume * 3600 / seconds
        if flow is None:
            assert not (0.1001 <= naive <= 999.9 and 60 <= seconds <= 86400), (volume, seconds)
            continue
        kept += 1
        assert 60 <= seconds <= 86400 and abs(float(flow) - naive) <= 1e-9 * naive
        # Pouring that flow for that long gives back the volume that was measured.
        assert flow * seconds / 3600 == Fraction(str(volume))
    assert kept > 5000


def test_the_body_is_a_certificate_unless_it_names_a_record():
    from api import irrigation_commissioning_runtime as runtime
    from pydantic import TypeAdapter, ValidationError

    body = TypeAdapter(runtime.CommissioningRequest)
    certificate = _payload()
    for given in (certificate, certificate.model_dump(mode="json")):
        assert type(body.validate_python(given)) is runtime.CommissioningCertificateInput
    soak = {"record": "field_soak", "field_id": "f", "soak_sec": 0, "reason": "sandy soil here"}
    assert type(body.validate_python(soak)) is runtime.FieldSoakRequest
    withdrawal = {"record": "withdrawal", "record_id": "r", "reason": "sandy soil here"}
    assert type(body.validate_python(withdrawal)) is runtime.RecordWithdrawalRequest
    for bad in (
        {**soak, "record": "soak"},
        {**soak, "record": None},
        {**soak, "record": "certificate"},
        {**soak, "set_by": "someone"},
        {**withdrawal, "record": "valve_flow_approval"},
        [],
        None,
    ):
        with pytest.raises(ValidationError):
            body.validate_python(bad)


def test_a_certificate_is_checked_as_it_was_before_there_were_records():
    """Same answer, to the letter, as a route that takes only a certificate; and the
    ``Idempotency-Key`` it never read is still not read."""
    from api.routers import irrigation_engineering as routes
    from core.canonical_schemas import UserRole, UserSchema
    from fastapi import FastAPI
    from fastapi.testclient import TestClient

    path = "/api/v1/irrigation/engineering/commissioning/certificates"
    before, now = FastAPI(), FastAPI()

    @before.post(path)
    def only_a_certificate(req: CommissioningCertificateInput):
        raise AssertionError("every body below is refused before the route runs")

    now.include_router(routes.router)
    user = UserSchema(user_id="u", tenant_id="t-other", role=UserRole.MANAGER, name_ar="u")
    for route in now.routes:
        for dependency in getattr(getattr(route, "dependant", None), "dependencies", ()):
            if dependency.name == "user":
                now.dependency_overrides[dependency.call] = lambda: user
    before, now = TestClient(before), TestClient(now)

    good = _payload().model_dump(mode="json")
    same_people = {**good, "reviewed_by": good["issued_by"]}
    bodies = [
        {},
        [],
        "text",
        7,
        None,
        {**good, "typo": 1},
        {**good, "record": None},
        {**good, "record": "certificate"},
        {**good, "commissioning_version": 0},
        {**good, "specification_digest": "short"},
        {**good, "tests": [{"test_id": "t"}]},
        {**good, "tested_at": "yesterday", "valid_until": 1.5},
        {**good, "valid_until": good["tested_at"]},
        same_people,
        *({key: value for key, value in good.items() if key != gone} for gone in good),
    ]
    refused = 0
    for body in bodies:
        if _accepted(body):
            continue  # an optional field left out
        old = before.post(path, json=body)
        new = now.post(path, json=body, headers={"Idempotency-Key": "x"})
        assert (old.status_code, new.status_code) == (422, 422), (body, old.text, new.text)
        assert new.json() == old.json(), body
        refused += 1
    assert refused > 20
    assert now.post(path, content=b"{").json() == before.post(path, content=b"{").json()
    # Past the body: the caller's tenant is the next check, whatever the key looks like.
    for key in ("not-a-uuid", "", "0" * 300):
        answer = now.post(path, json=good, headers={"Idempotency-Key": key})
        assert (answer.status_code, answer.json()["detail"]) == (403, "tenant mismatch")
    soak = {"record": "field_soak", "field_id": "f", "soak_sec": 0, "reason": "sandy soil here"}
    strict = now.post(path, json=soak, headers={"Idempotency-Key": "not-a-uuid"})
    assert strict.status_code == 400 and "UUID" in strict.json()["detail"]
    missing = now.post(path, json=soak)
    assert missing.json()["detail"] == {"error": "idempotency_key_required"}

    # What neither the database nor an error message can hold is refused by name, not with a 500.
    raw = json.dumps({**soak, "reason": "REASON", "soak_sec": 12345})
    for old, bad in (
        ("REASON", r"clay \ud800 loam"),
        ("REASON", r"clay \u0000 loam"),
        ("12345", "NaN"),
        ("12345", "1e999"),
        ("field_soak", r"\ud800"),
    ):
        sent = {"content": raw.replace(old, bad), "headers": {"Content-Type": "application/json"}}
        answer = now.post(path, **sent)
        assert (answer.status_code, answer.json()["detail"]) == (
            422,
            {"error": "value_not_storable"},
        ), bad


def _accepted(body) -> bool:
    from pydantic import ValidationError

    try:
        CommissioningCertificateInput.model_validate(body)
    except ValidationError:
        return False
    return True


TENANT = _payload().tenant_id


@pytest.mark.parametrize(
    "issuer, reviewer",
    [
        ("", "18"),
        (" ", "18"),
        ("17", "17 "),
        ("17", "017"),
        ("17", "17\n"),
        ("17", "+17"),
        ("17", "١٧"),
        ("18", "1٧"),
        ("Ahmed", "ahmed"),
        ("17", "17"),
        ("17", person_uuid(TENANT, "17")),
        ("22222222-2222-2222-2222-22222222222a", "22222222-2222-2222-2222-22222222222A"),
        ("22222222-2222-2222-2222-22222222222a", "2222222222222222222222222222222a"),
        ("22222222-2222-2222-2222-22222222222a", "{22222222-2222-2222-2222-22222222222a}"),
    ],
)
def test_a_certificate_names_two_people_and_each_in_one_spelling(issuer, reviewer):
    from pydantic import ValidationError

    body = _payload().model_dump(mode="json")
    for people in (("17", "18"), ("17", "1234567890"), ("17", person_uuid("other", "17"))):
        CommissioningCertificateInput.model_validate(
            body | dict(zip(("issued_by", "reviewed_by"), people, strict=True))
        )
    for people in ((issuer, reviewer), (reviewer, issuer)):
        with pytest.raises(ValidationError):
            CommissioningCertificateInput.model_validate(
                body | dict(zip(("issued_by", "reviewed_by"), people, strict=True))
            )
