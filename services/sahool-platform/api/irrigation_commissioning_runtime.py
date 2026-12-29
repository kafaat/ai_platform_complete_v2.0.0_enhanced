"""IRR-X1.1 digital commissioning runtime.

Builds a legal, versioned commissioning certificate from field tests and
evaluates a proposed operating scenario. Only decision-service can grant dispatch
authority for a plan. This module never dispatches controller commands.
"""

from __future__ import annotations

import hashlib
import json
import uuid
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from enum import StrEnum
from fractions import Fraction
from typing import Annotated, Any, Literal

import asyncpg
from fastapi import HTTPException
from pydantic import (
    AfterValidator,
    AllowInfNan,
    AwareDatetime,
    BaseModel,
    ConfigDict,
    Discriminator,
    Field,
    StringConstraints,
    Tag,
    ValidatorFunctionWrapHandler,
    WrapValidator,
    model_validator,
)

from api.farm_scope import (
    enforcement_requested,
    on_visible_field,
    person_uuid,
    refuse_ungranted_field,
)
from shared import automatic_irrigation_run as automatic_run
from shared.security.specialty_authority import (
    AuthorityRefused,
    require_distinct_approver,
    require_specialty,
    same_actor,
)

# A person as the auth service names them: the number of ``users.id``, or a UUID. Each has one
# spelling, so the issuer and the reviewer of a certificate cannot be one person written twice.
PersonId = Annotated[
    str,
    StringConstraints(
        pattern=r"^([1-9][0-9]{0,9}|[0-9a-fA-F]{8}(-[0-9a-fA-F]{4}){3}-[0-9a-fA-F]{12})$",
        to_lower=True,
    ),
]


class CommissioningState(StrEnum):
    DRAFT = "draft"
    TESTING = "testing"
    PENDING_REVIEW = "pending_review"
    PASS = "pass"
    DEGRADED = "degraded"
    FAIL = "fail"
    EXPIRED = "expired"
    REVOKED = "revoked"
    SUPERSEDED = "superseded"


class CommissioningTestOutcome(StrEnum):
    PASS = "pass"
    DEGRADED = "degraded"
    FAIL = "fail"


FINAL_STATES = {
    CommissioningState.PASS,
    CommissioningState.DEGRADED,
    CommissioningState.FAIL,
    CommissioningState.EXPIRED,
    CommissioningState.REVOKED,
    CommissioningState.SUPERSEDED,
}

ALLOWED_TRANSITIONS: dict[CommissioningState, set[CommissioningState]] = {
    CommissioningState.DRAFT: {CommissioningState.TESTING, CommissioningState.REVOKED},
    CommissioningState.TESTING: {
        CommissioningState.PENDING_REVIEW,
        CommissioningState.DRAFT,
        CommissioningState.REVOKED,
    },
    CommissioningState.PENDING_REVIEW: {
        CommissioningState.PASS,
        CommissioningState.DEGRADED,
        CommissioningState.FAIL,
        CommissioningState.TESTING,
        CommissioningState.REVOKED,
    },
    CommissioningState.PASS: {
        CommissioningState.EXPIRED,
        CommissioningState.REVOKED,
        CommissioningState.SUPERSEDED,
    },
    CommissioningState.DEGRADED: {
        CommissioningState.EXPIRED,
        CommissioningState.REVOKED,
        CommissioningState.SUPERSEDED,
    },
    CommissioningState.FAIL: {CommissioningState.SUPERSEDED, CommissioningState.REVOKED},
    CommissioningState.EXPIRED: {CommissioningState.SUPERSEDED},
    CommissioningState.REVOKED: {CommissioningState.SUPERSEDED},
    CommissioningState.SUPERSEDED: set(),
}

REQUIRED_TEST_TYPES = {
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
}

AUTOMATION_REQUIRED_TEST_TYPES = REQUIRED_TEST_TYPES | {
    "controller_connectivity",
    "valve_state",
}


class CommissioningTest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    test_id: str
    test_type: str
    outcome: CommissioningTestOutcome
    tested_at: datetime
    measured: dict[str, float | int | str | bool | None] = Field(default_factory=dict)
    design: dict[str, float | int | str | bool | None] = Field(default_factory=dict)
    tolerances: dict[str, float] = Field(default_factory=dict)
    evidence_digests: list[str] = Field(default_factory=list)
    notes: str | None = None

    @model_validator(mode="after")
    def validate_evidence(self) -> CommissioningTest:
        for digest in self.evidence_digests:
            if len(digest) != 64 or any(ch not in "0123456789abcdef" for ch in digest):
                raise ValueError("INVALID_EVIDENCE_DIGEST")
        return self


class CommissioningCertificateInput(BaseModel):
    model_config = ConfigDict(extra="forbid")
    certificate_id: str
    tenant_id: str
    field_id: str
    season_id: str | None = None
    system_id: str
    machine_id: str | None = None
    pump_id: str | None = None
    controller_id: str | None = None
    specification_version: str
    specification_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    capability_graph_digest: str = Field(pattern=r"^[0-9a-f]{64}$")
    commissioning_version: int = Field(ge=1)
    tested_at: datetime
    valid_until: datetime
    tests: list[CommissioningTest]
    safety_interlocks: dict[str, bool] = Field(default_factory=dict)
    execution_limits: dict[str, float | int | str | bool | None] = Field(default_factory=dict)
    requested_execution_modes: list[str] = Field(default_factory=list)
    issued_by: PersonId
    reviewed_by: PersonId
    supersedes_certificate_id: str | None = None

    @model_validator(mode="after")
    def validate_window_and_review(self) -> CommissioningCertificateInput:
        tested_at = self.tested_at if self.tested_at.tzinfo else self.tested_at.replace(tzinfo=UTC)
        valid_until = (
            self.valid_until if self.valid_until.tzinfo else self.valid_until.replace(tzinfo=UTC)
        )
        if valid_until <= tested_at:
            raise ValueError("COMMISSIONING_VALIDITY_WINDOW_INVALID")
        # As the columns hold them: an account's number and the uuid made of it are one person.
        if person_uuid(self.tenant_id, self.issued_by) == person_uuid(
            self.tenant_id, self.reviewed_by
        ):
            raise ValueError("INDEPENDENT_REVIEW_REQUIRED")
        return self


class CommissioningCertificate(BaseModel):
    model_config = ConfigDict(extra="forbid")
    certificate_id: str
    tenant_id: str
    field_id: str
    season_id: str | None
    system_id: str
    machine_id: str | None
    pump_id: str | None
    controller_id: str | None
    commissioning_version: int
    status: CommissioningState
    tested_at: datetime
    valid_until: datetime
    flow_curve_digest: str | None
    pressure_curve_digest: str | None
    power_curve_digest: str | None
    specification_digest: str
    capability_graph_digest: str
    safety_interlocks: dict[str, bool]
    execution_limits: dict[str, float | int | str | bool | None]
    permitted_execution_modes: list[str]
    blocking_failures: list[str]
    warnings: list[str]
    tests: list[CommissioningTest]
    issued_by: str
    reviewed_by: str
    supersedes_certificate_id: str | None
    certificate_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class ExecutionAuthorization(BaseModel):
    """Compatibility verdict for the supplied scenario. The digest is not a dispatch token."""

    model_config = ConfigDict(extra="forbid")
    result_kind: Literal["eligibility_preview"] = "eligibility_preview"
    persisted: Literal[False] = False
    dispatch_authorized: Literal[False] = False
    execution_allowed: bool = Field(
        description="Scenario eligibility only. No decision was authorized."
    )
    manual_execution_allowed: bool
    requested_mode: str
    certificate_id: str | None
    certificate_digest: str | None
    blocking_reasons: list[str]
    authorization_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


def _digest(payload: Any) -> str:
    raw = json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str)
    return hashlib.sha256(raw.encode("utf-8")).hexdigest()


def transition_commissioning_state(
    current: CommissioningState, target: CommissioningState
) -> CommissioningState:
    if target not in ALLOWED_TRANSITIONS[current]:
        raise ValueError(f"INVALID_COMMISSIONING_TRANSITION:{current.value}->{target.value}")
    return target


def build_commissioning_certificate(
    payload: CommissioningCertificateInput,
    *,
    now: datetime | None = None,
) -> CommissioningCertificate:
    current = now or datetime.now(UTC)
    if current.tzinfo is None:
        current = current.replace(tzinfo=UTC)

    latest_by_type: dict[str, CommissioningTest] = {}
    for test in payload.tests:
        prior = latest_by_type.get(test.test_type)
        if prior is None or test.tested_at > prior.tested_at:
            latest_by_type[test.test_type] = test

    automation_requested = any(
        mode in {"supervised", "automated"} for mode in payload.requested_execution_modes
    )
    required = AUTOMATION_REQUIRED_TEST_TYPES if automation_requested else REQUIRED_TEST_TYPES
    blockers: list[str] = []
    warnings: list[str] = []

    for test_type in sorted(required):
        test = latest_by_type.get(test_type)
        if test is None:
            blockers.append(f"MISSING_TEST:{test_type}")
        elif test.outcome == CommissioningTestOutcome.FAIL:
            blockers.append(f"FAILED_TEST:{test_type}")
        elif test.outcome == CommissioningTestOutcome.DEGRADED:
            warnings.append(f"DEGRADED_TEST:{test_type}")

    mandatory_interlocks = {
        "emergency_stop",
        "dry_run_protection",
        "overpressure_protection",
    }
    for name in sorted(mandatory_interlocks):
        if payload.safety_interlocks.get(name) is not True:
            blockers.append(f"INTERLOCK_NOT_VERIFIED:{name}")

    if automation_requested:
        for name in ("loss_of_communication_safe_state", "manual_override"):
            if payload.safety_interlocks.get(name) is not True:
                blockers.append(f"INTERLOCK_NOT_VERIFIED:{name}")
        if not payload.controller_id:
            blockers.append("CONTROLLER_ID_REQUIRED_FOR_AUTOMATION")

    if payload.valid_until <= current:
        blockers.append("CERTIFICATE_EXPIRED")

    permitted = ["recommendation_only"]
    if not any(reason.startswith("FAILED_TEST") for reason in blockers):
        permitted.extend(["manual_estimated", "manual_measured"])
    if not blockers:
        permitted.append("supervised")
        if "automated" in payload.requested_execution_modes:
            permitted.append("automated")

    if blockers:
        status = CommissioningState.FAIL
    elif warnings:
        status = CommissioningState.DEGRADED
    else:
        status = CommissioningState.PASS

    flow_curve_digest = None
    pressure_curve_digest = None
    power_curve_digest = None
    for test_type, attr in (
        ("pump_curve", "flow"),
        ("operating_pressure", "pressure"),
        ("voltage_drop", "power"),
    ):
        test = latest_by_type.get(test_type)
        if test:
            d = _digest(test.model_dump(mode="json"))
            if attr == "flow":
                flow_curve_digest = d
            elif attr == "pressure":
                pressure_curve_digest = d
            else:
                power_curve_digest = d

    body = {
        "certificate_id": payload.certificate_id,
        "tenant_id": payload.tenant_id,
        "field_id": payload.field_id,
        "season_id": payload.season_id,
        "system_id": payload.system_id,
        "machine_id": payload.machine_id,
        "pump_id": payload.pump_id,
        "controller_id": payload.controller_id,
        "commissioning_version": payload.commissioning_version,
        "status": status.value,
        "tested_at": payload.tested_at.isoformat(),
        "valid_until": payload.valid_until.isoformat(),
        "flow_curve_digest": flow_curve_digest,
        "pressure_curve_digest": pressure_curve_digest,
        "power_curve_digest": power_curve_digest,
        "specification_digest": payload.specification_digest,
        "capability_graph_digest": payload.capability_graph_digest,
        "safety_interlocks": dict(sorted(payload.safety_interlocks.items())),
        "execution_limits": payload.execution_limits,
        "permitted_execution_modes": sorted(set(permitted)),
        "blocking_failures": sorted(set(blockers)),
        "warnings": sorted(set(warnings)),
        "tests": [
            t.model_dump(mode="json") for t in sorted(payload.tests, key=lambda x: x.test_id)
        ],
        "issued_by": payload.issued_by,
        "reviewed_by": payload.reviewed_by,
        "supersedes_certificate_id": payload.supersedes_certificate_id,
    }
    return CommissioningCertificate(**body, certificate_digest=_digest(body))


def authorize_execution(
    *,
    requested_mode: str,
    certificate: CommissioningCertificate | None,
    now: datetime | None = None,
    decision_approved: bool,
    telemetry_fresh: bool,
    blocking_alarm: bool,
    execution_window_valid: bool,
    adapter_capable: bool,
) -> ExecutionAuthorization:
    current = now or datetime.now(UTC)
    reasons: list[str] = []
    automated = requested_mode in {"supervised", "automated"}

    if not automated and requested_mode not in {
        "recommendation_only",
        "manual_estimated",
        "manual_measured",
    }:
        reasons.append("UNSUPPORTED_EXECUTION_MODE")
    if not decision_approved:
        reasons.append("DECISION_NOT_APPROVED")
    if not execution_window_valid:
        reasons.append("EXECUTION_WINDOW_INVALID")
    if blocking_alarm:
        reasons.append("BLOCKING_ALARM")

    if automated:
        if certificate is None:
            reasons.append("VALID_COMMISSIONING_CERTIFICATE_REQUIRED")
        else:
            if certificate.status not in {CommissioningState.PASS, CommissioningState.DEGRADED}:
                reasons.append("COMMISSIONING_CERTIFICATE_NOT_OPERATIONAL")
            if certificate.valid_until <= current:
                reasons.append("COMMISSIONING_CERTIFICATE_EXPIRED")
            if requested_mode not in certificate.permitted_execution_modes:
                reasons.append("EXECUTION_MODE_NOT_CERTIFIED")
        if not adapter_capable:
            reasons.append("ADAPTER_NOT_CAPABLE")
        if not telemetry_fresh:
            reasons.append("TELEMETRY_STALE")

    manual_allowed = (
        requested_mode
        in {
            "recommendation_only",
            "manual_estimated",
            "manual_measured",
        }
        and decision_approved
        and execution_window_valid
        and not blocking_alarm
    )
    execution_allowed = not reasons and (not automated or certificate is not None)
    body = {
        "execution_allowed": execution_allowed,
        "manual_execution_allowed": manual_allowed,
        "requested_mode": requested_mode,
        "certificate_id": certificate.certificate_id if certificate else None,
        "certificate_digest": certificate.certificate_digest if certificate else None,
        "blocking_reasons": sorted(set(reasons)),
    }
    return ExecutionAuthorization(**body, authorization_digest=_digest(body))


# ── Persistence (table from migration v186) ──────────────────────────────────
# The routes in api/routers/irrigation_engineering.py own the HTTP contract and the tenant
# connection; the SQL they run on it lives here with the certificate it stores, so the router
# stays under its size ratchet.

# The newest version per system, and only if it is operational and unexpired: an older pass is
# never a fallback for a newer fail, revocation or expiry. A newest one on a farm the caller may not
# see is not found either (farm scope, ADR-0053), and no older one takes its place.
CURRENT_CERTIFICATE_SQL = f"""SELECT snapshot
   FROM (
       SELECT snapshot, status, valid_until, field_id
       FROM irrigation_commissioning_certificates_v2
       WHERE tenant_id = $1::uuid AND system_id = $2
       ORDER BY commissioning_version DESC, created_at DESC
       LIMIT 1
   ) AS latest
   WHERE status IN ('pass','degraded') AND valid_until > NOW()
     AND {on_visible_field("latest.field_id")}"""

# A certificate retires the older ones of its system, so they must be the caller's to write too.
_SYSTEM_OF_ANOTHER_FARM_SQL = """SELECT EXISTS (
     SELECT 1 FROM irrigation_commissioning_certificates_v2 c
      WHERE c.tenant_id = $1::uuid AND c.system_id = $2 AND NOT public.sc_field_writable(c.field_id))"""

_RETIRE_OLDER_OPERATIONAL_SQL = """UPDATE irrigation_commissioning_certificates_v2
      SET status = 'superseded'
    WHERE tenant_id = $1::uuid AND system_id = $2
      AND status IN ('pass','degraded')
      AND commissioning_version < $3"""

_INSERT_SQL = """INSERT INTO irrigation_commissioning_certificates_v2 (
       certificate_id, tenant_id, field_id, season_id, system_id,
       machine_id, pump_id, controller_id, specification_version,
       specification_digest, capability_graph_digest, commissioning_version,
       status, tested_at, valid_until, flow_curve_digest,
       pressure_curve_digest, power_curve_digest, safety_interlocks,
       execution_limits, permitted_execution_modes, blocking_failures,
       warnings, snapshot, certificate_digest, issued_by, reviewed_by,
       supersedes_certificate_id
   ) VALUES (
       $1, $2::uuid, $3, $4, $5, $6, $7, $8, $9, $10, $11, $12,
       $13, $14, $15, $16, $17, $18, $19::jsonb, $20::jsonb,
       $21::jsonb, $22::jsonb, $23::jsonb, $24::jsonb, $25,
       $26::uuid, $27::uuid, $28
   )"""


async def persist_commissioning_certificate(
    conn, user, certificate: CommissioningCertificate, specification_version: str
) -> None:
    """Write one certificate on the caller's tenant connection and transaction."""
    tenant_id = str(user.tenant_id)
    await refuse_ungranted_field(conn, user, certificate.field_id)
    if (
        enforcement_requested()
        and user.farm_scope_loaded
        and not user.farm_access_all
        and await conn.fetchval(_SYSTEM_OF_ANOTHER_FARM_SQL, tenant_id, certificate.system_id)
    ):
        # As for a version that is taken: it says no more than that the system has a certificate.
        raise HTTPException(409, "commissioning certificate conflict")
    if certificate.status.value in ("pass", "degraded"):
        # uq_irrigation_commissioning_one_current (v186) holds one pass/degraded row per system.
        # The current read takes the newest version only, so an older operational row is history:
        # retire it in this transaction, or a repaired system (pass, then fail, then pass) can
        # never be certified again (409). Older versions only, so an out-of-order older pass
        # still conflicts with a newer one.
        await conn.execute(
            _RETIRE_OLDER_OPERATIONAL_SQL,
            tenant_id,
            certificate.system_id,
            certificate.commissioning_version,
        )
    await conn.execute(
        _INSERT_SQL,
        certificate.certificate_id,
        tenant_id,
        certificate.field_id,
        certificate.season_id,
        certificate.system_id,
        certificate.machine_id,
        certificate.pump_id,
        certificate.controller_id,
        specification_version,
        certificate.specification_digest,
        certificate.capability_graph_digest,
        certificate.commissioning_version,
        certificate.status.value,
        certificate.tested_at,
        certificate.valid_until,
        certificate.flow_curve_digest,
        certificate.pressure_curve_digest,
        certificate.power_curve_digest,
        json.dumps(certificate.safety_interlocks),
        json.dumps(certificate.execution_limits),
        json.dumps(certificate.permitted_execution_modes),
        json.dumps(certificate.blocking_failures),
        json.dumps(certificate.warnings),
        certificate.model_dump_json(),
        certificate.certificate_digest,
        # The certificate itself keeps both as the request named them.
        person_uuid(tenant_id, certificate.issued_by),
        person_uuid(tenant_id, certificate.reviewed_by),
        certificate.supersedes_certificate_id,
    )


class ExecutionAuthorizationRequest(BaseModel):
    model_config = ConfigDict(extra="forbid")
    requested_mode: str
    certificate: CommissioningCertificate | None = None
    decision_approved: bool
    telemetry_fresh: bool = False
    blocking_alarm: bool = False
    execution_window_valid: bool
    adapter_capable: bool = False


# ── A valve's measured flow and a field's soak (v321, ADR-0060) ──────────────────────────────
#
# Two records an automatic run must prove, as append-only events in v186's commissioning tests:
#   valve flow test  somebody measures volume and time; ANOTHER person who holds the irrigation
#                    specialty approves it. The server computes the flow; a typed one is refused.
#   field soak       an agronomist (the irrigation specialty, server-side grant) sets it.
# The newest counts, by test time for a flow and by order of writing for a soak. Withdrawing the
# one that counts leaves none: an older record never comes back. Migration v321 enforces the
# author, the second person, the present actuator, the time and the limits again.
_SPECIALTY = "irrigation"
_FLOW, _SOAK = "valve_flow", "field_soak"


class _RecordRequest(BaseModel):
    model_config = ConfigDict(extra="forbid", str_strip_whitespace=True)


class ValveFlowTestRequest(_RecordRequest):
    record: Literal["valve_flow_test"]
    valve_id: str = Field(min_length=1, max_length=50)
    measured_volume_m3: float = Field(strict=True, gt=0, allow_inf_nan=False)
    duration_sec: int = Field(
        strict=True, ge=automatic_run.FLOW_TEST_SEC[0], le=automatic_run.FLOW_TEST_SEC[1]
    )
    instrument: str = Field(min_length=3, max_length=200)
    #: When the test ended.
    tested_at: AwareDatetime


class FieldSoakRequest(_RecordRequest):
    record: Literal["field_soak"]
    field_id: str = Field(min_length=1, max_length=50)
    soak_sec: int = Field(strict=True, ge=0, le=automatic_run.MAX_SOAK_SEC)
    reason: str = Field(min_length=10, max_length=2000)


class ValveFlowApprovalRequest(_RecordRequest):
    """``content_digest`` is the test the approver was shown; another one is refused."""

    record: Literal["valve_flow_approval"]
    record_id: str = Field(min_length=1, max_length=100)
    content_digest: str = Field(pattern=r"^[0-9a-f]{64}$")


class RecordWithdrawalRequest(_RecordRequest):
    record: Literal["withdrawal"]
    record_id: str = Field(min_length=1, max_length=100)
    reason: str = Field(min_length=10, max_length=2000)


# The bounds only keep the difference in per cent a number: no asset comes near them.
_Quantity = Annotated[
    float | None, Field(default=None, strict=True, ge=1e-6, le=1e12), AllowInfNan(False)
]


class DesignQuantities(BaseModel):
    """What the drawing says. The name fixes the unit, and the installed value is measured under the
    same name. What the drawing does not say is left out: nothing is assumed for it."""

    model_config = ConfigDict(extra="forbid")
    flow_lps: _Quantity
    pressure_bar: _Quantity
    power_kw: _Quantity
    length_m: _Quantity
    depth_m: _Quantity
    internal_diameter_mm: _Quantity
    volume_m3: _Quantity
    irrigated_area_ha: _Quantity
    application_efficiency: Annotated[_Quantity, Field(le=1)]

    @model_validator(mode="after")
    def _says_something(self):
        if not self.model_dump(exclude_none=True):
            raise ValueError("a design states at least one quantity")
        return self


def _issued(at: datetime) -> datetime:
    try:
        at = at.astimezone(UTC)
    except OverflowError as exc:  # the first or last day of the calendar
        raise ValueError("not a date a drawing can have") from exc
    if at > datetime.now(UTC) + timedelta(days=1):
        raise ValueError("a drawing is not issued in the future")
    return at


class AssetDesignRequest(_RecordRequest):
    """The design of one registered asset (ADR-0057), for its as-built to be compared with."""

    record: Literal["asset_design"]
    asset_id: uuid.UUID
    #: The field it serves: a stored specification always names one.
    field_id: str = Field(min_length=1, max_length=50)
    quantities: DesignQuantities
    #: The drawing or document, and when it was issued.
    source_reference: str = Field(min_length=3, max_length=500)
    observed_at: Annotated[AwareDatetime, AfterValidator(_issued)]


class AssetDesign(BaseModel):
    """The stored design. An as-built names it by ``specification_id`` and ``content_digest``."""

    model_config = ConfigDict(extra="forbid")
    record: Literal["asset_design"] = "asset_design"
    specification_id: str
    content_digest: str
    asset_id: uuid.UUID
    field_id: str
    quantities: dict[str, float]
    #: True when another design of the asset was entered after this one. The order is that of entry,
    #: not of the drawings' dates.
    newer_design_exists: bool


def _request_kind(body: Any) -> str | None:
    kind = body.get("record", "certificate") if isinstance(body, dict) else None
    return kind if isinstance(kind, str) else getattr(body, "record", "certificate")


def _checked_body(body: Any, handler: ValidatorFunctionWrapHandler) -> Any:
    """A certificate is checked as it was before there were records (the union would put its tag in
    every error's ``loc``); a record with a value nobody can store is refused by name."""
    if _request_kind(body) == "certificate":
        return CommissioningCertificateInput.model_validate(body, from_attributes=True)
    if isinstance(body, dict):
        # NUL, half a surrogate pair, NaN: PostgreSQL cannot keep them, and the last two cannot
        # even be repeated in a validation error.
        try:
            json.dumps(body, ensure_ascii=False, allow_nan=False).encode()
        except ValueError as exc:
            raise _refused(422, "value_not_storable") from exc
        if any("\0" in value for value in body.values() if isinstance(value, str)):
            raise _refused(422, "value_not_storable")
    return handler(body)


#: The body of ``POST …/commissioning/certificates``: a certificate, or one of the records.
CommissioningRequest = Annotated[
    Annotated[CommissioningCertificateInput, Tag("certificate")]
    | Annotated[ValveFlowTestRequest, Tag("valve_flow_test")]
    | Annotated[FieldSoakRequest, Tag("field_soak")]
    | Annotated[ValveFlowApprovalRequest, Tag("valve_flow_approval")]
    | Annotated[RecordWithdrawalRequest, Tag("withdrawal")]
    | Annotated[AssetDesignRequest, Tag("asset_design")],
    Discriminator(_request_kind),
    WrapValidator(_checked_body),
]


class CommissioningRecord(BaseModel):
    """One record as it stands now."""

    model_config = ConfigDict(extra="forbid")
    record_id: str
    record: Literal["valve_flow_test", "field_soak"]
    state: Literal["pending_approval", "in_force", "withdrawn", "valve_changed"]
    field_id: str
    valve_id: str | None
    actuator_device_id: str | None
    measured_volume_m3: float | None
    duration_sec: int | None
    #: Computed here, in both units, so that whoever approves sees a volume typed in litres.
    flow_m3_h: float | None
    flow_l_s: float | None
    instrument: str | None
    soak_sec: int | None
    reason: str | None
    tested_at: datetime
    recorded_by: str
    recorded_at: datetime
    approved_by: str | None
    approved_at: datetime | None
    withdrawn_by: str | None
    withdrawn_at: datetime | None
    withdrawal_reason: str | None
    content_digest: str


CommissioningAnswer = CommissioningCertificate | CommissioningRecord | AssetDesign


def tested_flow_m3_h(volume_m3: Any, duration_sec: Any) -> Fraction | None:
    """Measured volume over measured time; None when it cannot be one valve's flow."""
    shortest, longest = automatic_run.FLOW_TEST_SEC
    if (
        type(duration_sec) is not int
        or not shortest <= duration_sec <= longest
        or type(volume_m3) not in (int, float)
        or not 0 < volume_m3 < float("inf")
    ):
        return None
    flow = Fraction(repr(volume_m3)) * 3600 / duration_sec
    lowest, highest = automatic_run.FLOW_TEST_M3_H
    return flow if Fraction(repr(lowest)) <= flow <= highest else None


_RECORDS_MIGRATED_SQL = """SELECT EXISTS (SELECT 1 FROM pg_attribute
 WHERE attrelid = to_regclass('irrigation_commissioning_tests_v2') AND attname = 'record_event'
   AND NOT attisdropped)"""
# ``fits``: a flow test still speaks of the valve as it is now, with the same field and actuator,
# and began after the valve was registered and last given either.
_RECORDS_SQL = """
SELECT t.test_id, t.test_type, t.field_id, t.valve_id, t.actuator_device_id,
       t.measured_volume_m3::float8 AS measured_volume_m3, t.measured_duration_sec, t.instrument,
       t.soak_sec, t.reason, t.tested_at, t.recorded_by, t.created_at, t.record_seq,
       t.content_digest, a.recorded_by AS approved_by, a.created_at AS approved_at,
       w.recorded_by AS withdrawn_by, w.created_at AS withdrawn_at, w.reason AS withdrawal_reason,
       t.test_type = 'field_soak' OR v.valve_id IS NOT NULL AS fits
  FROM irrigation_commissioning_tests_v2 t
  LEFT JOIN irrigation_commissioning_tests_v2 a ON a.tenant_id = t.tenant_id
       AND a.refers_to_test_id = t.test_id AND a.record_event = 'approved'
  LEFT JOIN irrigation_commissioning_tests_v2 w ON w.tenant_id = t.tenant_id
       AND w.refers_to_test_id = t.test_id AND w.record_event = 'withdrawn'
  LEFT JOIN irrigation_valves v ON v.tenant_id = t.tenant_id AND v.valve_id = t.valve_id
       AND v.device_id = t.actuator_device_id AND v.field_id = t.field_id
       AND t.tested_at - make_interval(secs => t.measured_duration_sec)
           > GREATEST(v.created_at, v.binding_changed_at)
 WHERE t.tenant_id = $1::uuid AND t.record_event = 'recorded'
   AND t.test_type IN ('valve_flow', 'field_soak')
"""
_ONE_RECORD_SQL = _RECORDS_SQL + " AND t.test_id = $2"
# The newest of each kind per valve or field: approved flow tests, flow tests still waiting, soaks.
# A withdrawn one keeps its place, so that nothing older takes it. So does one of a field on a farm
# the caller may not see (a valve that was moved): it is left out last (farm scope, ADR-0053).
_NEWEST_RECORDS_SQL = f"""
WITH records AS ({_RECORDS_SQL} AND ($2::text IS NULL OR t.field_id = $2))
SELECT * FROM (
(SELECT DISTINCT ON (valve_id) 'flow' AS role, r.* FROM records r
  WHERE test_type = 'valve_flow' AND approved_by IS NOT NULL
  ORDER BY valve_id, tested_at DESC, record_seq DESC)
UNION ALL
(SELECT DISTINCT ON (valve_id) 'waiting', r.* FROM records r
  WHERE test_type = 'valve_flow' AND approved_by IS NULL AND withdrawn_by IS NULL AND fits
  ORDER BY valve_id, tested_at DESC, record_seq DESC)
UNION ALL
(SELECT DISTINCT ON (field_id) 'soak', r.* FROM records r
  WHERE test_type = 'field_soak' ORDER BY field_id, record_seq DESC)
) newest WHERE {on_visible_field("newest.field_id")}
"""
_INSERT_RECORD_SQL = """
INSERT INTO irrigation_commissioning_tests_v2
    (test_id, tenant_id, field_id, system_id, test_type, outcome, tested_at, snapshot,
     content_digest, record_event, refers_to_test_id, recorded_by, reason, valve_id,
     actuator_device_id, measured_volume_m3, measured_duration_sec, instrument, soak_sec)
VALUES ($1, $2::uuid, $3, $4, $5, 'not_graded', COALESCE($6, clock_timestamp()), $7::jsonb,
        $8, $9, $10, $11, $12, $13, $14, $15::numeric, $16, $17, $18)
ON CONFLICT (refers_to_test_id, record_event) WHERE refers_to_test_id IS NOT NULL DO NOTHING
"""


def _presented(row) -> CommissioningRecord:
    is_flow = row["test_type"] == _FLOW
    flow = tested_flow_m3_h(row["measured_volume_m3"], row["measured_duration_sec"])
    if row["withdrawn_by"] is not None:
        state = "withdrawn"
    elif not row["fits"]:
        state = "valve_changed"
    else:
        state = "pending_approval" if is_flow and row["approved_by"] is None else "in_force"
    same = (
        "field_id valve_id actuator_device_id measured_volume_m3 instrument soak_sec reason"
        " tested_at recorded_by approved_by approved_at withdrawn_by withdrawn_at"
        " withdrawal_reason content_digest"
    )
    return CommissioningRecord(
        record_id=row["test_id"],
        record="valve_flow_test" if is_flow else "field_soak",
        state=state,
        duration_sec=row["measured_duration_sec"],
        flow_m3_h=None if flow is None else float(flow),
        flow_l_s=None if flow is None else round(float(flow / Fraction("3.6")), 3),
        recorded_at=row["created_at"],
        **{key: row[key] for key in same.split()},
    )


async def newest_commissioning_records(
    conn, tenant_id: str, field_id: str | None = None
) -> dict[str, dict[str, CommissioningRecord]]:
    """``flow`` and ``waiting`` by valve, ``soak`` by field; empty on a database without v321.

    ``flow`` and ``soak`` hold the newest record whatever its state: it counts only while its
    ``state`` is ``in_force``.
    """
    newest: dict[str, dict[str, CommissioningRecord]] = {"flow": {}, "waiting": {}, "soak": {}}
    if await conn.fetchval(_RECORDS_MIGRATED_SQL) is True:
        for row in await conn.fetch(_NEWEST_RECORDS_SQL, tenant_id, field_id):
            key = row["field_id"] if row["role"] == "soak" else row["valve_id"]
            newest[row["role"]][key] = _presented(row)
    return newest


def _refused(status: int, code: str) -> HTTPException:
    return HTTPException(status_code=status, detail={"error": code})


async def _require_agronomist(conn, user, *, recorded_by: str | None = None) -> None:
    """A currently granted irrigation specialty (ADR-0052), whatever SAHOOL_SPECIALTY_ENFORCE says:
    these records let water flow without a person. With ``recorded_by``: and not that person."""
    from api.routers.rbac import load_specialties

    try:
        require_specialty(await load_specialties(conn, user), _SPECIALTY)
        if recorded_by is not None:
            require_distinct_approver(recorded_by, user)
    except AuthorityRefused as refused:
        raise HTTPException(status_code=403, detail=refused.detail()) from refused


async def _write_event(conn, user, *, kind, event, field_id, subject, refers_to=None, **values):
    """Append one event; its digest covers everything it says, its own id included."""
    test_id = f"ctr_{uuid.uuid4().hex}"
    said = {"test_id": test_id, "event": event, "test_type": kind, "field_id": field_id}
    said |= {"refers_to_test_id": refers_to, "recorded_by": str(user.user_id), **values}
    volume = values.get("measured_volume_m3")
    try:
        await conn.execute(
            _INSERT_RECORD_SQL,
            test_id,
            str(user.tenant_id),
            field_id,
            subject,
            kind,
            values.get("tested_at"),
            json.dumps(said, default=str),
            _digest(said),
            event,
            refers_to,
            str(user.user_id),
            values.get("reason"),
            values.get("valve_id"),
            values.get("actuator_device_id"),
            # Every digit that was checked: a float cast in SQL keeps 15 of them and may round past
            # the limit.
            None if volume is None else Decimal(repr(volume)),
            values.get("measured_duration_sec"),
            values.get("instrument"),
            values.get("soak_sec"),
        )
    except asyncpg.CheckViolationError as exc:
        # The rules above said yes, so what they read has changed since: a withdrawal in between.
        raise _refused(409, "commissioning_record_refused_by_the_database") from exc
    return test_id


async def _record_valve_flow_test(conn, user, req: ValveFlowTestRequest) -> str:
    if tested_flow_m3_h(req.measured_volume_m3, req.duration_sec) is None:
        raise _refused(422, "valve_flow_test_implausible")
    if enforcement_requested() and user.farm_scope_loaded:
        # The field before the valve, the order in which deleting a field takes them (its foreign key
        # clears the valve's): the other way round the two wait for each other. A valve that moves
        # between this read and the lock was changed since the test, which is refused below.
        field_id = await conn.fetchval(
            "SELECT field_id FROM irrigation_valves WHERE valve_id = $1 AND tenant_id = $2::uuid",
            req.valve_id,
            str(user.tenant_id),
        )
        await _refuse_ungranted_farm(conn, user, field_id, "valve_not_found")
    # The database's clock, which its own check uses too: this server's may run ahead of it.
    valve = await conn.fetchrow(
        "SELECT field_id, device_id, created_at, clock_timestamp() AS now,"
        " GREATEST(created_at, binding_changed_at) AS bound_since FROM irrigation_valves"
        " WHERE valve_id = $1 AND tenant_id = $2::uuid FOR SHARE",
        req.valve_id,
        str(user.tenant_id),
    )
    if valve is None:
        raise _refused(404, "valve_not_found")
    if valve["field_id"] is None:
        raise _refused(409, "valve_has_no_field")
    if valve["device_id"] is None:
        raise _refused(409, "valve_has_no_actuator")
    await _assert_field_visible(conn, valve["field_id"])
    if req.tested_at > valve["now"]:
        raise _refused(422, "valve_flow_test_in_the_future")
    # It must have begun after the row and its last change of actuator or field: nothing says what
    # stood there before.
    took = timedelta(seconds=req.duration_sec)
    if req.tested_at <= valve["created_at"] + took:
        raise _refused(409, "valve_registered_after_test")
    if req.tested_at <= valve["bound_since"] + took:
        raise _refused(409, "valve_changed_since_test")
    return await _write_event(
        conn,
        user,
        kind=_FLOW,
        event="recorded",
        field_id=valve["field_id"],
        subject=f"valve:{req.valve_id}",
        tested_at=req.tested_at,
        valve_id=req.valve_id,
        actuator_device_id=valve["device_id"],
        measured_volume_m3=req.measured_volume_m3,
        measured_duration_sec=req.duration_sec,
        instrument=req.instrument,
    )


async def _assert_field_visible(conn, field_id: str) -> None:
    from api.platform_runtime import _assert_field_in_tenant

    await _assert_field_in_tenant(conn, field_id)


async def _refuse_ungranted_farm(
    conn, user, field_id: str | None, missing: str | None = None
) -> None:
    """A record is a write: farm scope on (ADR-0053), a field with no farm is the owner's to write,
    and one of an ungranted farm answers as ``missing`` does. Nothing is asked with it off."""
    await refuse_ungranted_field(conn, user, field_id, missing and {"error": missing})


async def _record_field_soak(conn, user, req: FieldSoakRequest) -> str:
    await _refuse_ungranted_farm(conn, user, req.field_id)
    await _require_agronomist(conn, user)
    await _assert_field_visible(conn, req.field_id)
    return await _write_event(
        conn,
        user,
        kind=_SOAK,
        event="recorded",
        field_id=req.field_id,
        subject=f"field:{req.field_id}",
        soak_sec=req.soak_sec,
        reason=req.reason,
    )


async def _read_record(conn, user, record_id: str) -> CommissioningRecord:
    row = await conn.fetchrow(_ONE_RECORD_SQL, str(user.tenant_id), record_id)
    if row is None:
        raise _refused(404, "commissioning_record_not_found")
    return _presented(row)


async def _require_own_record(conn, user, record: CommissioningRecord) -> None:
    """A record on a farm the caller was not given answers like one that does not exist."""
    await _refuse_ungranted_farm(conn, user, record.field_id, "commissioning_record_not_found")
    await _assert_field_visible(conn, record.field_id)


async def _close_record(conn, user, req, record: CommissioningRecord) -> None:
    """Approve a flow test, or withdraw a record. Said twice it is written once."""
    is_flow = record.record == "valve_flow_test"
    if isinstance(req, ValveFlowApprovalRequest):
        if not is_flow:
            raise _refused(409, "field_soak_needs_no_approval")
        await _require_agronomist(conn, user, recorded_by=record.recorded_by)
        if req.content_digest != record.content_digest:
            raise _refused(409, "commissioning_record_differs_from_the_one_shown")
        if record.state in ("withdrawn", "valve_changed"):
            raise _refused(409, f"commissioning_record_{record.state}")
        event, said = "approved", {"approved_digest": req.content_digest}
    else:
        # Withdrawing only ever stops a run, so whoever recorded a test may take it back alone.
        if not (is_flow and same_actor(record.recorded_by, user.user_id)):
            await _require_agronomist(conn, user)
        event, said = "withdrawn", {"reason": req.reason}
    await _write_event(
        conn,
        user,
        kind=_FLOW if is_flow else _SOAK,
        event=event,
        field_id=record.field_id,
        subject=f"valve:{record.valve_id}" if is_flow else f"field:{record.field_id}",
        refers_to=record.record_id,
        **said,
    )


async def store_commissioning_record(
    user, req, idempotency_key: str | None
) -> CommissioningRecord | AssetDesign:
    """Write one record or one decision about it, once per ``Idempotency-Key``.

    A design needs no key: its content is its identity.
    """
    if isinstance(req, AssetDesignRequest):
        return await store_asset_design(user, req)
    from api.command_store import CommandStore
    from api.idempotency import _idem_key, _idempotent, model_digest
    from api.platform_runtime import get_pool, tenant_connection

    command_id = _idem_key(idempotency_key)
    if not command_id:
        raise _refused(400, "idempotency_key_required")
    async with tenant_connection(user) as conn:
        if await conn.fetchval(_RECORDS_MIGRATED_SQL) is not True:
            raise _refused(503, "commissioning_records_not_migrated")

        async def work() -> dict:
            if isinstance(req, ValveFlowTestRequest):
                record_id = await _record_valve_flow_test(conn, user, req)
            elif isinstance(req, FieldSoakRequest):
                record_id = await _record_field_soak(conn, user, req)
            else:
                record_id = req.record_id
                record = await _read_record(conn, user, record_id)
                await _require_own_record(conn, user, record)
                await _close_record(conn, user, req, record)
            return (await _read_record(conn, user, record_id)).model_dump(mode="json")

        async def as_it_is_now(stored: dict) -> dict:
            record = await _read_record(conn, user, stored["record_id"])
            await _require_own_record(conn, user, record)
            return record.model_dump(mode="json")

        stored = await _idempotent(
            CommandStore(get_pool(), conn=conn),
            command_id,
            work,
            command_type=f"commissioning.{req.record}",
            actor_id=str(user.user_id),
            tenant_id=str(user.tenant_id),
            payload={"record": req.record},
            # The person is part of the request: a key is no way to read somebody else's answer.
            request_digest=model_digest(req, str(user.user_id)),
            # Sent again after a withdrawal, an approval must not answer "in force".
            present_replay=as_it_is_now,
        )
    return CommissioningRecord.model_validate(stored)


# field-management-service owns the register (v320); it is only read here.
_DESIGNED_ASSET_SQL = """
SELECT a.kind, p.field_id AS asset_field,
       (SELECT r.status FROM farm_asset_revisions r
         WHERE r.tenant_id = a.tenant_id AND r.asset_id = a.asset_id
         ORDER BY r.revision DESC LIMIT 1) AS status
  FROM fields f JOIN farm_assets a ON a.tenant_id = f.tenant_id AND a.farm_id = f.farm_id
  LEFT JOIN LATERAL irrigation_row_place(
       a.tenant_id, a.hydraulic_node_id, a.pump_id, a.machine_id, a.well_id) p ON true
 WHERE f.tenant_id = $1::uuid AND f.field_id = $2 AND a.asset_id = $3
"""
_STORED_DESIGN_SQL = """
SELECT s.specification_id, EXISTS (
         SELECT 1 FROM irrigation_system_specifications n
          WHERE n.tenant_id = s.tenant_id AND n.system_id = s.system_id
            AND n.specification ? 'asset_id' AND n.created_at > s.created_at) AS newer_design_exists
  FROM irrigation_system_specifications s
 WHERE s.tenant_id = $1::uuid AND s.system_id = $2 AND s.content_digest = $3
"""


async def store_asset_design(user, req: AssetDesignRequest) -> AssetDesign:
    """Keep the design of an asset. The same design sent again is the one already stored."""
    from api.irrigation_state_guard import persist_manual_specification
    from api.platform_runtime import tenant_connection

    tenant, asset = str(user.tenant_id), str(req.asset_id)
    quantities = req.quantities.model_dump(exclude_none=True)
    async with tenant_connection(user) as conn:
        await _refuse_ungranted_farm(conn, user, req.field_id)
        await _assert_field_visible(conn, req.field_id)
        if await conn.fetchval("SELECT to_regclass('public.farm_assets')") is None:
            raise _refused(503, "asset_register_not_migrated")
        found = await conn.fetchrow(_DESIGNED_ASSET_SQL, tenant, req.field_id, req.asset_id)
        if found is None:
            raise _refused(404, "asset_not_found")
        if found["status"] == "retired":
            raise _refused(409, "asset_retired")
        # The rules v320 applies to the as-built, asked before there is a design nobody can use.
        if found["kind"] in ("road", "building") or found["asset_field"] not in (
            None,
            req.field_id,
        ):
            raise _refused(422, "design_not_for_asset")
        specification = {
            "tenant_id": tenant,
            "field_id": req.field_id,
            "system_id": asset,
            "asset_id": asset,
            **quantities,
            "evidence_level": "user_declared",
            "source_reference": req.source_reference,
            "observed_at": req.observed_at.isoformat(),
        }
        digest = _digest(specification)
        await persist_manual_specification(
            conn,
            {
                "specification": specification,
                "specification_digest": digest,
                "field_id": req.field_id,
                "season_id": None,
                "system_id": asset,
            },
            user.user_id,
        )
        stored = await conn.fetchrow(_STORED_DESIGN_SQL, tenant, asset, digest)
    return AssetDesign(
        specification_id=stored["specification_id"],
        content_digest=digest,
        asset_id=req.asset_id,
        field_id=req.field_id,
        quantities=quantities,
        newer_design_exists=stored["newer_design_exists"],
    )
