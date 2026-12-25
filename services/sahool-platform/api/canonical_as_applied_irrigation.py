"""M2.11 canonical as-applied irrigation truth.

Fuses one authorized irrigation plan with controller receipts and measured
flow/pressure/runtime/position observations. The module is append-only in
intent, never dispatches a command, and only emits a verified as-applied truth
when identity, lineage, telemetry freshness, sequence integrity and coverage
checks all pass.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from typing import Any

SCHEMA_VERSION = "canonical_as_applied_irrigation.v1"
PRODUCT_VERSION = "as-applied-irrigation/1.1.0"
REQUIRED_OBSERVATION_TYPES = {"flow", "pressure", "runtime", "position"}
# A cumulative water-meter totalizer reading (m3). Not required by the swept-controller
# profile; it is what makes a fixed-block (valve) run's volume a measurement (v316).
METER_OBSERVATION_TYPE = "meter_volume"
ALLOWED_OBSERVATION_TYPES = REQUIRED_OBSERVATION_TYPES | {METER_OBSERVATION_TYPE}
TERMINAL_RECEIPT_STATES = {"completed", "stopped", "failed", "cancelled"}
START_RECEIPT_STATES = {"accepted", "running"}

# ── Applied-volume quality (APPLIED-IRRIGATION-NEVER-MEASURED-01, ADR-0049) ──
# The same vocabulary the manual confirm uses (#2004: measured_meter is a meter reading), with
# the owner's three levels for the automatic path. Only the first two may enter the ledger or a
# settlement; an estimate is never labelled, booked or settled as measured.
VOLUME_QUALITY_MEASURED = "measured_meter"  # meter totalizer delta across the confirmed interval
VOLUME_QUALITY_DERIVED = "derived_flow_time"  # measured flow x device-confirmed open interval
VOLUME_QUALITY_PROVISIONAL = "estimated_provisional"  # planned/unconfirmed: never booked
LEDGER_ELIGIBLE_VOLUME_QUALITIES = frozenset({VOLUME_QUALITY_MEASURED, VOLUME_QUALITY_DERIVED})

PROFILE_SWEPT_CONTROLLER = "swept_controller"
PROFILE_FIXED_BLOCK_VALVE = "fixed_block_valve"
APPLICATION_PROFILES = frozenset({PROFILE_SWEPT_CONTROLLER, PROFILE_FIXED_BLOCK_VALVE})

# Meter vs flow x time beyond this relative gap is a conflict: the meter wins and the conflict is
# named, never averaged. Same +/-15 % as the manual deviation and the controller variance gates.
# The base is the METER (|meter - flow x time| / meter): the meter is the measurement the other
# is checked against, so 100 m3 metered vs 117.5 by flow is a 17.5 % conflict, not 14.9 %.
METER_FLOW_CONFLICT_TOLERANCE = 0.15
# A fixed-block run cannot have delivered more than the capability graph's maximum flow over its
# open time, counted from when the OPEN was sent: the device may have opened then and its ack come
# later. The margin covers the meter; same +/-15 %.
HARDWARE_FLOW_LIMIT_TOLERANCE = 0.15
VOLUME_ABOVE_HARDWARE_LIMIT = "VOLUME_EXCEEDS_HARDWARE_FLOW_LIMIT"
HARDWARE_LIMIT_NOT_ON_RECORD = "HARDWARE_FLOW_LIMIT_NOT_ON_RECORD"
# ADR-0058: nothing on record says where the field's water comes from, so no share was asked for it.
WATER_SOURCE_NOT_ON_RECORD = "WATER_SOURCE_NOT_ON_RECORD"
METER_ZERO_WHILE_FLOW_MEASURED = "METER_ZERO_WHILE_FLOW_MEASURED"
METER_FLOW_CONFLICT_METER_WINS = "METER_FLOW_TIME_CONFLICT_METER_WINS"
SHARED_METER_OVERLAP = "METER_SHARED_WITH_OVERLAPPING_VALVE"
MANUAL_BOOKING_OVERLAP = "MANUAL_IRRIGATION_VERIFIED_FOR_SAME_WINDOW"
# A bracketing meter reading must lie this close to the confirmed open (before it) and close
# (after it). Hours-away readings bracket other water (an earlier or later run, a leak).
METER_BRACKET_TOLERANCE_MINUTES = 10
# flow x time needs at least this many samples in EACH half of the confirmed interval (the
# midpoint belongs to the second half): one sample, or samples bunched in one part of the run,
# extrapolated across it is not a measurement.
FLOW_MIN_SAMPLES_PER_HALF = 2

# Explicit unit tables. A bare "gal" is refused: US and imperial gallons differ by 20 %.
_VOLUME_UNIT_TO_M3 = {
    "m3": 1.0,
    "m^3": 1.0,
    "l": 0.001,
    "litre": 0.001,
    "liter": 0.001,
    "gal_us": 0.003785411784,
    "gal_imp": 0.00454609,
}
_FLOW_UNIT_TO_LPS = {
    "lps": 1.0,
    "l/s": 1.0,
    "m3/h": 1000.0 / 3600.0,
    "m3_h": 1000.0 / 3600.0,
    "gpm_us": 3.785411784 / 60.0,
    "gpm_imp": 4.54609 / 60.0,
}
_AMBIGUOUS_UNITS = {"gal", "gallon", "gallons", "gpm"}


def _unit_factor(unit: Any, table: dict[str, float], kind: str) -> float:
    key = str(unit or "").strip().lower()
    if key in _AMBIGUOUS_UNITS:
        raise ValueError(f"{kind}_UNIT_AMBIGUOUS:{key}")
    if key not in table:
        raise ValueError(f"{kind}_UNIT_UNKNOWN:{key or '-'}")
    return table[key]


def meter_volume_to_m3(value: Any, unit: Any) -> float:
    """A totalizer reading in m3; an unknown or ambiguous unit is refused, never guessed."""
    number = _finite(value)
    if number is None or number < 0:
        raise ValueError("METER_VOLUME_VALUE_INVALID")
    return number * _unit_factor(unit, _VOLUME_UNIT_TO_M3, "METER_VOLUME")


def flow_rate_to_lps(value: Any, unit: Any) -> float:
    """A flow rate in L/s; an unknown or ambiguous unit is refused, never guessed."""
    number = _finite(value)
    if number is None or number < 0:
        raise ValueError("FLOW_RATE_VALUE_INVALID")
    return number * _unit_factor(unit, _FLOW_UNIT_TO_LPS, "FLOW_RATE")


def _digest(payload: Any) -> str:
    return hashlib.sha256(
        json.dumps(payload, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _utc(value: str | datetime) -> datetime:
    dt = (
        value
        if isinstance(value, datetime)
        else datetime.fromisoformat(value.replace("Z", "+00:00"))
    )
    if dt.tzinfo is None:
        dt = dt.replace(tzinfo=UTC)
    return dt.astimezone(UTC)


def _finite(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    result = float(value)
    return result if math.isfinite(result) else None


@dataclass(frozen=True)
class AuthorizedIrrigationPlan:
    tenant_id: str
    field_id: str
    season_id: str
    machine_id: str
    controller_id: str
    decision_id: str
    authorization_id: str
    execution_plan_id: str
    planned_start_at: str
    planned_end_at: str
    planned_depth_mm: float
    planned_volume_m3: float
    planned_area_ha: float
    irrigation_capability_digest: str
    commissioning_certification_digest: str
    decision_content_digest: str
    plan_digest: str
    # How the run's as-applied truth is built (v316). The swept-controller default keeps every
    # M2.11 plan digest unchanged; another profile is digest-bound.
    application_profile: str = PROFILE_SWEPT_CONTROLLER
    # Which opening of a sealed run (v335), from 1; the planned volume is then this opening's own.
    # None: the whole plan. Digest-bound when given.
    run_opening: int | None = None

    @property
    def evidence_key(self) -> str:
        """What this run's readings and sequences are keyed by: two openings of a plan never share."""
        if self.run_opening is None:
            return self.execution_plan_id
        return f"{self.execution_plan_id}#{self.run_opening}"

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class IrrigationExecutionReceipt:
    tenant_id: str
    field_id: str
    machine_id: str
    controller_id: str
    execution_plan_id: str
    receipt_id: str
    state: str
    sequence_number: int
    observed_at: str
    controller_command_digest: str
    payload_digest: str
    receipt_digest: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class AsAppliedObservation:
    tenant_id: str
    field_id: str
    machine_id: str
    controller_id: str
    execution_plan_id: str
    observation_type: str
    sequence_number: int
    observed_at: str
    value: float
    unit: str
    source_message_id: str
    payload_digest: str
    observation_digest: str

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


@dataclass(frozen=True)
class CanonicalAsAppliedIrrigationTruth:
    schema_version: str
    product_version: str
    tenant_id: str
    field_id: str
    season_id: str
    machine_id: str
    controller_id: str
    decision_id: str
    authorization_id: str
    execution_plan_id: str
    status: str
    verification_status: str
    actual_start_at: str | None
    actual_end_at: str | None
    actual_runtime_minutes: float | None
    actual_volume_m3: float | None
    actual_depth_mm: float | None
    actual_area_ha: float | None
    mean_flow_lps: float | None
    mean_pressure_bar: float | None
    position_coverage_percent: float | None
    planned_volume_m3: float
    planned_depth_mm: float
    volume_variance_m3: float | None
    volume_variance_percent: float | None
    depth_variance_mm: float | None
    depth_variance_percent: float | None
    completion_ratio: float | None
    water_ledger_eligible: bool
    source_receipt_digests: list[str]
    source_observation_digests: list[str]
    source_lineage: dict[str, str]
    blocking_reasons: list[str]
    limitations: list[str]
    as_applied_digest: str
    # How the applied volume is known (VOLUME_QUALITY_*). Digest-bound; persisted in the truth
    # snapshot, so consumers can tell a measurement from a derivation and an estimate.
    volume_quality: str = VOLUME_QUALITY_PROVISIONAL
    # Only for a provisional truth: the planned volume the run is assumed to have applied until a
    # measurement arrives. Never booked, never settled; actual_volume_m3 stays None.
    provisional_volume_m3: float | None = None
    measurement: dict[str, Any] = field(default_factory=dict)

    def to_dict(self) -> dict[str, Any]:
        return asdict(self)


def build_authorized_irrigation_plan(
    *,
    tenant_id: str,
    field_id: str,
    season_id: str,
    machine_id: str,
    controller_id: str,
    decision_id: str,
    authorization_id: str,
    execution_plan_id: str,
    planned_start_at: str | datetime,
    planned_end_at: str | datetime,
    planned_depth_mm: float,
    planned_volume_m3: float,
    planned_area_ha: float,
    irrigation_capability_digest: str,
    commissioning_certification_digest: str,
    decision_content_digest: str,
    application_profile: str = PROFILE_SWEPT_CONTROLLER,
    run_opening: int | None = None,
) -> AuthorizedIrrigationPlan:
    start, end = _utc(planned_start_at), _utc(planned_end_at)
    if end <= start:
        raise ValueError("PLANNED_TIME_WINDOW_INVALID")
    values = [planned_depth_mm, planned_volume_m3, planned_area_ha]
    if any(_finite(v) is None or float(v) <= 0 for v in values):
        raise ValueError("PLANNED_IRRIGATION_QUANTITY_INVALID")
    for name, value in {
        "IRRIGATION_CAPABILITY_DIGEST": irrigation_capability_digest,
        "COMMISSIONING_CERTIFICATION_DIGEST": commissioning_certification_digest,
        "DECISION_CONTENT_DIGEST": decision_content_digest,
    }.items():
        if not isinstance(value, str) or len(value) != 64:
            raise ValueError(f"{name}_REQUIRED")
    payload = {
        "tenant_id": tenant_id,
        "field_id": field_id,
        "season_id": season_id,
        "machine_id": machine_id,
        "controller_id": controller_id,
        "decision_id": decision_id,
        "authorization_id": authorization_id,
        "execution_plan_id": execution_plan_id,
        "planned_start_at": start.isoformat(),
        "planned_end_at": end.isoformat(),
        "planned_depth_mm": float(planned_depth_mm),
        "planned_volume_m3": float(planned_volume_m3),
        "planned_area_ha": float(planned_area_ha),
        "irrigation_capability_digest": irrigation_capability_digest,
        "commissioning_certification_digest": commissioning_certification_digest,
        "decision_content_digest": decision_content_digest,
    }
    if application_profile not in APPLICATION_PROFILES:
        raise ValueError("APPLICATION_PROFILE_INVALID")
    digested = (
        payload
        if application_profile == PROFILE_SWEPT_CONTROLLER
        else {**payload, "application_profile": application_profile}
    )
    if run_opening is not None:
        if application_profile != PROFILE_FIXED_BLOCK_VALVE:
            raise ValueError("RUN_OPENING_NEEDS_A_VALVE")
        if type(run_opening) is not int or run_opening < 1:
            raise ValueError("RUN_OPENING_INVALID")
        digested = {**digested, "run_opening": run_opening}
    return AuthorizedIrrigationPlan(
        **payload,
        plan_digest=_digest(digested),
        application_profile=application_profile,
        run_opening=run_opening,
    )


def build_execution_receipt(
    *,
    tenant_id: str,
    field_id: str,
    machine_id: str,
    controller_id: str,
    execution_plan_id: str,
    receipt_id: str,
    state: str,
    sequence_number: int,
    observed_at: str | datetime,
    controller_command_digest: str,
    payload_digest: str,
) -> IrrigationExecutionReceipt:
    if state not in {"accepted", "running", *TERMINAL_RECEIPT_STATES}:
        raise ValueError("INVALID_EXECUTION_RECEIPT_STATE")
    if sequence_number < 0:
        raise ValueError("INVALID_RECEIPT_SEQUENCE")
    if len(controller_command_digest) != 64 or len(payload_digest) != 64:
        raise ValueError("RECEIPT_SOURCE_DIGEST_REQUIRED")
    payload = {
        "tenant_id": tenant_id,
        "field_id": field_id,
        "machine_id": machine_id,
        "controller_id": controller_id,
        "execution_plan_id": execution_plan_id,
        "receipt_id": receipt_id,
        "state": state,
        "sequence_number": sequence_number,
        "observed_at": _utc(observed_at).isoformat(),
        "controller_command_digest": controller_command_digest,
        "payload_digest": payload_digest,
    }
    return IrrigationExecutionReceipt(**payload, receipt_digest=_digest(payload))


def build_as_applied_observation(
    *,
    tenant_id: str,
    field_id: str,
    machine_id: str,
    controller_id: str,
    execution_plan_id: str,
    observation_type: str,
    sequence_number: int,
    observed_at: str | datetime,
    value: float,
    unit: str,
    source_message_id: str,
    payload_digest: str,
) -> AsAppliedObservation:
    if observation_type not in ALLOWED_OBSERVATION_TYPES:
        raise ValueError("UNSUPPORTED_AS_APPLIED_OBSERVATION_TYPE")
    number = _finite(value)
    if number is None or number < 0:
        raise ValueError("INVALID_AS_APPLIED_OBSERVATION_VALUE")
    if sequence_number < 0 or not source_message_id:
        raise ValueError("INVALID_AS_APPLIED_OBSERVATION_IDENTITY")
    if len(payload_digest) != 64:
        raise ValueError("OBSERVATION_PAYLOAD_DIGEST_REQUIRED")
    expected_units = {
        "flow": "lps",
        "pressure": "bar",
        "runtime": "minutes",
        "position": "percent",
        METER_OBSERVATION_TYPE: "m3",
    }
    if unit != expected_units[observation_type]:
        raise ValueError("AS_APPLIED_OBSERVATION_UNIT_MISMATCH")
    if observation_type == "position" and number > 100:
        raise ValueError("POSITION_PERCENT_OUT_OF_RANGE")
    payload = {
        "tenant_id": tenant_id,
        "field_id": field_id,
        "machine_id": machine_id,
        "controller_id": controller_id,
        "execution_plan_id": execution_plan_id,
        "observation_type": observation_type,
        "sequence_number": sequence_number,
        "observed_at": _utc(observed_at).isoformat(),
        "value": number,
        "unit": unit,
        "source_message_id": source_message_id,
        "payload_digest": payload_digest,
    }
    return AsAppliedObservation(**payload, observation_digest=_digest(payload))


def build_canonical_as_applied_irrigation_truth(
    *,
    plan: AuthorizedIrrigationPlan,
    receipts: list[IrrigationExecutionReceipt],
    observations: list[AsAppliedObservation],
    now: str | datetime,
    maximum_telemetry_age_minutes: int = 30,
    maximum_volume_variance_percent: float = 15.0,
    minimum_position_coverage_percent: float = 90.0,
    runtime_window_tolerance_minutes: float = 2.0,
) -> CanonicalAsAppliedIrrigationTruth:
    current = _utc(now)
    blockers: list[str] = []
    limitations: list[str] = []

    def identity_matches(item: Any) -> bool:
        return all(
            getattr(item, k) == getattr(plan, k)
            for k in ("tenant_id", "field_id", "machine_id", "controller_id", "execution_plan_id")
        )

    valid_receipts = [r for r in receipts if identity_matches(r)]
    if len(valid_receipts) != len(receipts):
        blockers.append("EXECUTION_RECEIPT_IDENTITY_MISMATCH")
    valid_observations = [o for o in observations if identity_matches(o)]
    if len(valid_observations) != len(observations):
        blockers.append("AS_APPLIED_OBSERVATION_IDENTITY_MISMATCH")

    for items, prefix in ((valid_receipts, "RECEIPT"), (valid_observations, "OBSERVATION")):
        ordered = sorted(items, key=lambda x: (x.sequence_number, _utc(x.observed_at)))
        seen_seq: set[int] = set()
        seen_time: datetime | None = None
        for item in ordered:
            t = _utc(item.observed_at)
            if item.sequence_number in seen_seq:
                blockers.append(f"{prefix}_SEQUENCE_REPLAY")
            if seen_time is not None and t <= seen_time:
                blockers.append(f"{prefix}_TIMESTAMP_REPLAY_OR_OUT_OF_ORDER")
            seen_seq.add(item.sequence_number)
            seen_time = t
            age = (current - t).total_seconds() / 60.0
            if age < 0:
                blockers.append(f"{prefix}_IN_FUTURE")

    if not valid_receipts:
        blockers.append("EXECUTION_RECEIPT_REQUIRED")
    terminal = [r for r in valid_receipts if r.state in TERMINAL_RECEIPT_STATES]
    if not terminal:
        blockers.append("TERMINAL_EXECUTION_RECEIPT_REQUIRED")
    final_receipt = max(terminal, key=lambda r: r.sequence_number) if terminal else None
    if final_receipt and final_receipt.state != "completed":
        blockers.append(f"EXECUTION_{final_receipt.state.upper()}")

    by_type: dict[str, list[AsAppliedObservation]] = {k: [] for k in ALLOWED_OBSERVATION_TYPES}
    for item in valid_observations:
        by_type[item.observation_type].append(item)
    for kind in sorted(REQUIRED_OBSERVATION_TYPES):
        if not by_type[kind]:
            blockers.append(f"AS_APPLIED_{kind.upper()}_OBSERVATION_REQUIRED")
    # Freshness is per signal: the freshest reading of one kind (e.g. a position
    # sample a minute old) must not vouch for a stale reading of another kind
    # (e.g. a flow sample from three days ago) that the volume is computed from.
    for kind in sorted(REQUIRED_OBSERVATION_TYPES):
        if not by_type[kind]:
            continue
        latest = max(_utc(o.observed_at) for o in by_type[kind])
        if (current - latest).total_seconds() / 60.0 > maximum_telemetry_age_minutes:
            blockers.append("AS_APPLIED_TELEMETRY_STALE")
            blockers.append(f"AS_APPLIED_{kind.upper()}_TELEMETRY_STALE")

    flow_values = [o.value for o in by_type["flow"]]
    pressure_values = [o.value for o in by_type["pressure"]]
    runtime_values = [o.value for o in by_type["runtime"]]
    position_values = [o.value for o in by_type["position"]]
    mean_flow = sum(flow_values) / len(flow_values) if flow_values else None
    mean_pressure = sum(pressure_values) / len(pressure_values) if pressure_values else None
    runtime_minutes = max(runtime_values) if runtime_values else None
    coverage = (max(position_values) - min(position_values)) if len(position_values) >= 2 else None
    if coverage is not None and coverage < minimum_position_coverage_percent:
        blockers.append("POSITION_COVERAGE_BELOW_ACCEPTANCE_THRESHOLD")
    if position_values and coverage is None:
        # One position sample measures a point, not a swept area: the irrigated
        # area (and therefore the applied depth) is unknown, not "fully covered".
        blockers.append("POSITION_COVERAGE_UNMEASURED")

    actual_volume = (
        mean_flow * runtime_minutes * 0.06
        if mean_flow is not None and runtime_minutes is not None
        else None
    )
    actual_area = plan.planned_area_ha * (coverage / 100.0) if coverage is not None else None
    actual_depth = (
        actual_volume / (actual_area * 10.0)
        if actual_volume is not None and actual_area and actual_area > 0
        else None
    )
    volume_variance = actual_volume - plan.planned_volume_m3 if actual_volume is not None else None
    volume_variance_pct = (
        100.0 * volume_variance / plan.planned_volume_m3 if volume_variance is not None else None
    )
    depth_variance = actual_depth - plan.planned_depth_mm if actual_depth is not None else None
    depth_variance_pct = (
        100.0 * depth_variance / plan.planned_depth_mm if depth_variance is not None else None
    )
    completion_ratio = actual_volume / plan.planned_volume_m3 if actual_volume is not None else None
    if (
        volume_variance_pct is not None
        and abs(volume_variance_pct) > maximum_volume_variance_percent
    ):
        blockers.append("AS_APPLIED_VOLUME_VARIANCE_EXCEEDS_TOLERANCE")

    actual_start = min(
        (_utc(r.observed_at) for r in valid_receipts if r.state in {"accepted", "running"}),
        default=None,
    )
    actual_end = _utc(final_receipt.observed_at) if final_receipt else None
    # The measured runtime must fit inside the window the controller receipts
    # bracket. Without this, 300 runtime-minutes inside an 18-minute
    # running->completed window verify whenever the plan volume agrees.
    if final_receipt is not None and actual_start is None:
        blockers.append("EXECUTION_START_RECEIPT_REQUIRED")
    if runtime_minutes is not None and actual_start is not None and actual_end is not None:
        window_minutes = (actual_end - actual_start).total_seconds() / 60.0
        if window_minutes < 0:
            blockers.append("EXECUTION_RECEIPT_WINDOW_INVALID")
        elif runtime_minutes > window_minutes + runtime_window_tolerance_minutes:
            blockers.append("AS_APPLIED_RUNTIME_EXCEEDS_RECEIPT_WINDOW")
    # A ledger-eligible truth must carry the quantities the ledger records;
    # an unknown depth is not zero millimetres.
    if actual_volume is None or actual_depth is None:
        blockers.append("AS_APPLIED_DEPTH_OR_VOLUME_UNDETERMINED")
    blockers = sorted(set(blockers))
    verified = not blockers
    volume_quality = (
        VOLUME_QUALITY_DERIVED if actual_volume is not None else VOLUME_QUALITY_PROVISIONAL
    )
    source_lineage = {
        "plan_digest": plan.plan_digest,
        "decision_content_digest": plan.decision_content_digest,
        "irrigation_capability_digest": plan.irrigation_capability_digest,
        "commissioning_certification_digest": plan.commissioning_certification_digest,
        "authorization_id": plan.authorization_id,
    }
    payload = {
        "schema_version": SCHEMA_VERSION,
        "tenant_id": plan.tenant_id,
        "field_id": plan.field_id,
        "season_id": plan.season_id,
        "machine_id": plan.machine_id,
        "controller_id": plan.controller_id,
        "decision_id": plan.decision_id,
        "authorization_id": plan.authorization_id,
        "execution_plan_id": plan.execution_plan_id,
        "actual_start_at": actual_start.isoformat() if actual_start else None,
        "actual_end_at": actual_end.isoformat() if actual_end else None,
        "actual_runtime_minutes": runtime_minutes,
        "actual_volume_m3": actual_volume,
        "actual_depth_mm": actual_depth,
        "actual_area_ha": actual_area,
        "mean_flow_lps": mean_flow,
        "mean_pressure_bar": mean_pressure,
        "position_coverage_percent": coverage,
        "planned_volume_m3": plan.planned_volume_m3,
        "planned_depth_mm": plan.planned_depth_mm,
        "volume_variance_m3": volume_variance,
        "volume_variance_percent": volume_variance_pct,
        "depth_variance_mm": depth_variance,
        "depth_variance_percent": depth_variance_pct,
        "completion_ratio": completion_ratio,
        "source_receipt_digests": sorted(r.receipt_digest for r in valid_receipts),
        "source_observation_digests": sorted(o.observation_digest for o in valid_observations),
        "source_lineage": source_lineage,
        "blocking_reasons": blockers,
        "volume_quality": volume_quality,
    }
    return CanonicalAsAppliedIrrigationTruth(
        schema_version=SCHEMA_VERSION,
        product_version=PRODUCT_VERSION,
        tenant_id=plan.tenant_id,
        field_id=plan.field_id,
        season_id=plan.season_id,
        machine_id=plan.machine_id,
        controller_id=plan.controller_id,
        decision_id=plan.decision_id,
        authorization_id=plan.authorization_id,
        execution_plan_id=plan.execution_plan_id,
        status="verified" if verified else "blocked",
        verification_status="verified" if verified else "unverified",
        actual_start_at=payload["actual_start_at"],
        actual_end_at=payload["actual_end_at"],
        actual_runtime_minutes=runtime_minutes,
        actual_volume_m3=actual_volume,
        actual_depth_mm=actual_depth,
        actual_area_ha=actual_area,
        mean_flow_lps=mean_flow,
        mean_pressure_bar=mean_pressure,
        position_coverage_percent=coverage,
        planned_volume_m3=plan.planned_volume_m3,
        planned_depth_mm=plan.planned_depth_mm,
        volume_variance_m3=volume_variance,
        volume_variance_percent=volume_variance_pct,
        depth_variance_mm=depth_variance,
        depth_variance_percent=depth_variance_pct,
        completion_ratio=completion_ratio,
        water_ledger_eligible=verified,
        source_receipt_digests=payload["source_receipt_digests"],
        source_observation_digests=payload["source_observation_digests"],
        source_lineage=source_lineage,
        blocking_reasons=blockers,
        limitations=limitations,
        as_applied_digest=_digest(payload),
        volume_quality=volume_quality,
        provisional_volume_m3=None if actual_volume is not None else plan.planned_volume_m3,
    )


def observation_series(observation: AsAppliedObservation) -> str:
    """The device a reading came from (``plan|device|sensor|instant|value`` source ids)."""
    parts = str(observation.source_message_id).split("|")
    return parts[1] if len(parts) >= 3 and parts[1] else UNIDENTIFIED_SERIES


#: A reading whose source device cannot be read from its identity: it may be any meter, so it is
#: never part of a measured series.
UNIDENTIFIED_SERIES = ""


def meter_interval_volume(
    readings: list[tuple[str, datetime, float]],
    start: datetime,
    end: datetime,
    *,
    other_intervals: list[tuple[datetime, datetime]] = (),
    bracket_tolerance_minutes: float = METER_BRACKET_TOLERANCE_MINUTES,
) -> dict[str, Any]:
    """Meter consumption over ``[start, end]`` from cumulative totalizer readings (m3) — pure.

    ``readings`` are ``(series, at, m3)``; one series is one meter. More than one series is
    ambiguous (unreliable): two meters are never merged into one series nor added together.
    The start reading is the latest within ``bracket_tolerance_minutes`` before ``start``, the
    end reading the earliest within it after ``end``. The bracket must not overlap another run
    of the same actuator (``other_intervals``): such a delta holds that run's water too, so it
    would be booked twice. A reading lower than the one before it is a reset/rollover: the
    interval is unreliable with the reason, never a negative consumption. Two different values at
    one instant inside the bracket are a conflict and make it unreliable too.
    """
    from datetime import timedelta

    out: dict[str, Any] = {
        "volume_m3": None,
        "reliable": False,
        "reasons": [],
        "resets": [],
        "start_reading": None,
        "end_reading": None,
    }
    series = sorted({key for key, _at, _v in readings})
    if UNIDENTIFIED_SERIES in series:
        out["reasons"].append("METER_SERIES_UNIDENTIFIED")
        return out
    if len(series) > 1:
        out["reasons"].append("METER_SERIES_AMBIGUOUS")
        out["series"] = series
        return out
    by_time: dict[datetime, set[float]] = {}
    for _key, at, value in readings:
        by_time.setdefault(at, set()).add(float(value))
    conflicting = sorted(at for at, values in by_time.items() if len(values) > 1)
    ordered = sorted((at, next(iter(v))) for at, v in by_time.items() if len(v) == 1)
    tolerance = timedelta(minutes=bracket_tolerance_minutes)
    before = [r for r in ordered if start - tolerance <= r[0] <= start]
    after = [r for r in ordered if end <= r[0] <= end + tolerance]
    if not before:
        out["reasons"].append("METER_START_READING_REQUIRED")
    if not after:
        out["reasons"].append("METER_END_READING_REQUIRED")
    if not before or not after:
        return out
    first, last = before[-1], after[0]
    out["start_reading"] = {"at": first[0].isoformat(), "m3": first[1]}
    out["end_reading"] = {"at": last[0].isoformat(), "m3": last[1]}
    if any(o_start < last[0] and o_end > first[0] for o_start, o_end in other_intervals):
        out["reasons"].append("METER_BRACKET_SPANS_ANOTHER_RUN")
    inside = [at.isoformat() for at in conflicting if first[0] <= at <= last[0]]
    if inside:
        out["reasons"].append("METER_READINGS_CONFLICT_SAME_INSTANT")
        out["conflicting_instants"] = inside
    window = [r for r in ordered if first[0] <= r[0] <= last[0]]
    total = 0.0
    for (_t0, v0), (t1, v1) in zip(window, window[1:], strict=False):
        if v1 < v0:
            out["resets"].append({"at": t1.isoformat(), "from_m3": v0, "to_m3": v1})
        else:
            total += v1 - v0
    if out["resets"]:
        out["reasons"].append("METER_RESET_IN_INTERVAL")
    if not out["reasons"]:
        out["volume_m3"] = total
        out["reliable"] = True
    return out


# Why the confirmed interval of a run may be longer than its water ran (``closing_command``). A meter
# still measures the volume, but the run shows no flow: volume / time would be too small.
RUN_LENGTH_UNCERTAIN = (
    "CLOSE_AFTER_DEVICE_TIMER",
    "ANOTHER_CLOSE_CONFIRMED_DURING_THE_RUN",
    "EARLIER_CLOSE_UNCONFIRMED",
)


def build_fixed_block_as_applied_truth(
    *,
    plan: AuthorizedIrrigationPlan,
    receipts: list[IrrigationExecutionReceipt],
    observations: list[AsAppliedObservation],
    now: str | datetime,
    conflict_tolerance: float = METER_FLOW_CONFLICT_TOLERANCE,
    other_run_intervals: list[tuple[datetime, datetime]] = (),
    maximum_flow_lps: float | None = None,
    open_sent_at: datetime | None = None,
    flow_time_excluded: str | None = None,
    shared_meter_intervals: list[tuple[datetime, datetime]] = (),
    manual_intervals: list[tuple[datetime, datetime]] = (),
    water_source_unrecorded: bool = False,
) -> CanonicalAsAppliedIrrigationTruth:
    """As-applied truth of an automatic fixed-block (valve) run — pure.

    The open interval is bounded by DEVICE-CONFIRMED receipts (a signed device ack of the OPEN
    and of the CLOSE); a planned duration or a local auto-close nobody reported does not bound
    it. Quality, strongest first:

    * ``measured_meter`` — the meter totalizer delta across the confirmed interval;
    * ``derived_flow_time`` — mean measured flow inside the interval x its confirmed length;
    * ``estimated_provisional`` — anything less: ``actual_volume_m3`` stays None, the planned
      volume is carried as ``provisional_volume_m3`` and the truth is never ledger-eligible.

    Meter and flow x time disagreeing beyond ``conflict_tolerance`` keeps the meter and names
    the conflict. An overrun above the plan is recorded and surfaced, not blocked: the water was
    applied, and hiding it would understate use. The irrigated area is the plan's block area
    (a valve wets a fixed block), stated as a limitation, so depth = volume / area.

    ``flow_time_excluded`` names why flow x time may not measure this interval (``closing_command``);
    the flow readings still count as proof that water ran.

    Held (named blocker, evidence kept, nothing booked):

    * more water than ``maximum_flow_lps`` (the capability graph the run was authorized with)
      delivers from ``open_sent_at`` (the ack may be late) to the confirmed close. Without a limit
      on record that is a limitation, never a default;
    * a meter that did not move although any flow reading in the interval is positive;
    * a meter that also measured another valve open at the same time (``shared_meter_intervals``);
    * a verified manual irrigation of the field at the same time (``manual_intervals``).
    """
    current = _utc(now)
    blockers: list[str] = []
    limitations: list[str] = ["AREA_IS_PLANNED_BLOCK_AREA"]

    def identity_matches(item: Any) -> bool:
        return all(
            getattr(item, k) == getattr(plan, k)
            for k in ("tenant_id", "field_id", "machine_id", "controller_id", "execution_plan_id")
        )

    valid_receipts = [r for r in receipts if identity_matches(r)]
    if len(valid_receipts) != len(receipts):
        blockers.append("EXECUTION_RECEIPT_IDENTITY_MISMATCH")
    valid_observations = [o for o in observations if identity_matches(o)]
    if len(valid_observations) != len(observations):
        blockers.append("AS_APPLIED_OBSERVATION_IDENTITY_MISMATCH")
    for item in [*valid_receipts, *valid_observations]:
        if _utc(item.observed_at) > current:
            blockers.append("AS_APPLIED_EVIDENCE_IN_FUTURE")

    starts = [_utc(r.observed_at) for r in valid_receipts if r.state in START_RECEIPT_STATES]
    terminal = [r for r in valid_receipts if r.state in TERMINAL_RECEIPT_STATES]
    actual_start = min(starts) if starts else None
    final_receipt = max(terminal, key=lambda r: _utc(r.observed_at)) if terminal else None
    actual_end = _utc(final_receipt.observed_at) if final_receipt else None
    if actual_start is None:
        blockers.append("OPEN_NOT_DEVICE_CONFIRMED")
    if final_receipt is None:
        # The firmware's local auto-close is broadcast on the mesh only, so a run that ended on
        # its timer has no confirmed end: its interval (and any volume over it) is unknown.
        blockers.append("CLOSE_NOT_DEVICE_CONFIRMED")
    elif final_receipt.state != "completed":
        blockers.append(f"EXECUTION_{final_receipt.state.upper()}")
    interval_ok = actual_start is not None and actual_end is not None
    if interval_ok and actual_end <= actual_start:
        blockers.append("EXECUTION_RECEIPT_WINDOW_INVALID")
        interval_ok = False
    runtime_minutes = (actual_end - actual_start).total_seconds() / 60.0 if interval_ok else None

    meter = {"reliable": False, "reasons": ["METER_NOT_EVALUATED"], "volume_m3": None}
    flow_values: list[float] = []
    if interval_ok:
        meter = meter_interval_volume(
            [
                (observation_series(o), _utc(o.observed_at), o.value)
                for o in valid_observations
                if o.observation_type == METER_OBSERVATION_TYPE
            ],
            actual_start,
            actual_end,
            other_intervals=[(_utc(a), _utc(b)) for a, b in other_run_intervals],
        )
        flows = [
            o
            for o in valid_observations
            if o.observation_type == "flow" and actual_start <= _utc(o.observed_at) <= actual_end
        ]
        flow_values = [o.value for o in flows]
    flow_reason = None
    if flow_values:
        times = [_utc(o.observed_at) for o in flows]
        midpoint = actual_start + (actual_end - actual_start) / 2
        if len({observation_series(o) for o in flows}) > 1:
            flow_reason = "FLOW_SERIES_AMBIGUOUS"
        elif (
            sum(1 for t in times if t < midpoint) < FLOW_MIN_SAMPLES_PER_HALF
            or sum(1 for t in times if t >= midpoint) < FLOW_MIN_SAMPLES_PER_HALF
        ):
            flow_reason = "FLOW_SAMPLES_INSUFFICIENT"
    if flow_time_excluded is not None:
        flow_reason = flow_time_excluded
    mean_flow = sum(flow_values) / len(flow_values) if flow_values else None
    derived_volume = (
        mean_flow * runtime_minutes * 0.06
        if mean_flow is not None and runtime_minutes is not None and flow_reason is None
        else None
    )
    measurement: dict[str, Any] = {
        "meter": meter,
        "flow_samples_in_interval": len(flow_values),
        "derived_volume_m3": derived_volume,
        "flow_reason": flow_reason,
        "conflict": None,
    }
    if flow_reason is not None:
        limitations.append(flow_reason)
    if meter.get("reliable"):
        volume_quality = VOLUME_QUALITY_MEASURED
        actual_volume = float(meter["volume_m3"])
        if derived_volume is not None:
            gap = abs(actual_volume - derived_volume)
            # A zero meter against measured flow is a conflict of unbounded size (None, not inf:
            # the truth is stored as JSON).
            relative = gap / actual_volume if actual_volume > 0 else None
            if (relative is None and gap > 0) or (
                relative is not None and relative > conflict_tolerance
            ):
                measurement["conflict"] = {
                    "kind": "METER_FLOW_TIME_CONFLICT",
                    "meter_m3": actual_volume,
                    "flow_time_m3": derived_volume,
                    "relative_gap_to_meter": relative,
                    "resolution": "meter_wins" if actual_volume > 0 else "held",
                }
                limitations.append(METER_FLOW_CONFLICT_METER_WINS)
        if actual_volume <= 0 and any(value > 0 for value in flow_values):
            blockers.append(METER_ZERO_WHILE_FLOW_MEASURED)
    elif derived_volume is not None:
        volume_quality = VOLUME_QUALITY_DERIVED
        actual_volume = derived_volume
        limitations.extend(r for r in meter.get("reasons", []) if r != "METER_NOT_EVALUATED")
    else:
        volume_quality = VOLUME_QUALITY_PROVISIONAL
        actual_volume = None
        blockers.append("AS_APPLIED_VOLUME_NOT_MEASURED")
        limitations.extend(r for r in meter.get("reasons", []) if r != "METER_NOT_EVALUATED")
    if actual_volume is not None:
        if maximum_flow_lps is None:
            limitations.append(HARDWARE_LIMIT_NOT_ON_RECORD)
        else:
            opened = min(actual_start, _utc(open_sent_at or actual_start))
            longest_minutes = (actual_end - opened).total_seconds() / 60.0
            deliverable = maximum_flow_lps * longest_minutes * 0.06
            measurement["hardware_limit_m3"] = deliverable
            if actual_volume > deliverable * (1.0 + HARDWARE_FLOW_LIMIT_TOLERANCE):
                blockers.append(VOLUME_ABOVE_HARDWARE_LIMIT)
        # A metered volume covers its bracket, which is wider than the run itself.
        ends = [
            _utc(meter[key]["at"]) for key in ("start_reading", "end_reading") if meter.get(key)
        ]
        first, last = min([actual_start, *ends]), max([actual_end, *ends])
        if any(_utc(a) < last and _utc(b) > first for a, b in shared_meter_intervals):
            blockers.append(SHARED_METER_OVERLAP)
        if any(_utc(a) < actual_end and _utc(b) > actual_start for a, b in manual_intervals):
            blockers.append(MANUAL_BOOKING_OVERLAP)

    actual_area = plan.planned_area_ha
    actual_depth = actual_volume / (actual_area * 10.0) if actual_volume is not None else None
    volume_variance = actual_volume - plan.planned_volume_m3 if actual_volume is not None else None
    volume_variance_pct = (
        100.0 * volume_variance / plan.planned_volume_m3 if volume_variance is not None else None
    )
    depth_variance = actual_depth - plan.planned_depth_mm if actual_depth is not None else None
    depth_variance_pct = (
        100.0 * depth_variance / plan.planned_depth_mm if depth_variance is not None else None
    )
    completion_ratio = actual_volume / plan.planned_volume_m3 if actual_volume is not None else None
    if volume_variance is not None and volume_variance > 0:
        measurement["overrun_m3"] = volume_variance
        limitations.append("OVERRUN_ABOVE_PLAN")
    blockers = sorted(set(blockers))
    if water_source_unrecorded:
        limitations.append(WATER_SOURCE_NOT_ON_RECORD)
    limitations = sorted(set(limitations))
    verified = not blockers and volume_quality in LEDGER_ELIGIBLE_VOLUME_QUALITIES
    provisional_volume = None if actual_volume is not None else plan.planned_volume_m3
    source_lineage = {
        "plan_digest": plan.plan_digest,
        "decision_content_digest": plan.decision_content_digest,
        "irrigation_capability_digest": plan.irrigation_capability_digest,
        "commissioning_certification_digest": plan.commissioning_certification_digest,
        "authorization_id": plan.authorization_id,
        "application_profile": PROFILE_FIXED_BLOCK_VALVE,
    }
    # The same keys as FIXED_BLOCK_DIGESTED: a stored truth is checked against its digest by them.
    payload = {
        "schema_version": SCHEMA_VERSION,
        "application_profile": PROFILE_FIXED_BLOCK_VALVE,
        "tenant_id": plan.tenant_id,
        "execution_plan_id": plan.execution_plan_id,
        "actual_start_at": actual_start.isoformat() if actual_start else None,
        "actual_end_at": actual_end.isoformat() if actual_end else None,
        "actual_runtime_minutes": runtime_minutes,
        "actual_volume_m3": actual_volume,
        "actual_depth_mm": actual_depth,
        "volume_quality": volume_quality,
        "provisional_volume_m3": provisional_volume,
        "measurement": measurement,
        "source_receipt_digests": sorted(r.receipt_digest for r in valid_receipts),
        "source_observation_digests": sorted(o.observation_digest for o in valid_observations),
        "source_lineage": source_lineage,
        "blocking_reasons": blockers,
        "limitations": limitations,
    }
    return CanonicalAsAppliedIrrigationTruth(
        schema_version=SCHEMA_VERSION,
        product_version=PRODUCT_VERSION,
        tenant_id=plan.tenant_id,
        field_id=plan.field_id,
        season_id=plan.season_id,
        machine_id=plan.machine_id,
        controller_id=plan.controller_id,
        decision_id=plan.decision_id,
        authorization_id=plan.authorization_id,
        execution_plan_id=plan.execution_plan_id,
        status="verified" if verified else "blocked",
        verification_status="verified" if verified else "unverified",
        actual_start_at=payload["actual_start_at"],
        actual_end_at=payload["actual_end_at"],
        actual_runtime_minutes=runtime_minutes,
        actual_volume_m3=actual_volume,
        actual_depth_mm=actual_depth,
        actual_area_ha=actual_area,
        mean_flow_lps=mean_flow,
        mean_pressure_bar=None,
        position_coverage_percent=None,
        planned_volume_m3=plan.planned_volume_m3,
        planned_depth_mm=plan.planned_depth_mm,
        volume_variance_m3=volume_variance,
        volume_variance_percent=volume_variance_pct,
        depth_variance_mm=depth_variance,
        depth_variance_percent=depth_variance_pct,
        completion_ratio=completion_ratio,
        water_ledger_eligible=verified,
        source_receipt_digests=payload["source_receipt_digests"],
        source_observation_digests=payload["source_observation_digests"],
        source_lineage=source_lineage,
        blocking_reasons=blockers,
        limitations=limitations,
        as_applied_digest=_digest(payload),
        volume_quality=volume_quality,
        provisional_volume_m3=provisional_volume,
        measurement=measurement,
    )


#: What a fixed-block truth's digest covers, by the names its stored snapshot uses.
FIXED_BLOCK_DIGESTED = (
    "schema_version",
    "tenant_id",
    "execution_plan_id",
    "actual_start_at",
    "actual_end_at",
    "actual_runtime_minutes",
    "actual_volume_m3",
    "actual_depth_mm",
    "volume_quality",
    "provisional_volume_m3",
    "measurement",
    "source_receipt_digests",
    "source_observation_digests",
    "source_lineage",
    "blocking_reasons",
    "limitations",
)


def fixed_block_truth_digest(snapshot: dict[str, Any]) -> str:
    """The digest a stored snapshot of :func:`build_fixed_block_as_applied_truth` must carry."""
    return _digest(
        {
            "application_profile": PROFILE_FIXED_BLOCK_VALVE,
            **{key: snapshot.get(key) for key in FIXED_BLOCK_DIGESTED},
        }
    )


def as_applied_truth_to_water_ledger_event(
    truth: CanonicalAsAppliedIrrigationTruth,
) -> dict[str, Any]:
    """Return a non-persisting ledger event only for verified measured water."""
    if truth.status != "verified" or not truth.water_ledger_eligible:
        return {"status": "blocked", "blocking_reasons": truth.blocking_reasons}
    if truth.volume_quality not in LEDGER_ELIGIBLE_VOLUME_QUALITIES:
        # An estimate never enters the water ledger, whatever its status says.
        return {"status": "blocked", "blocking_reasons": ["AS_APPLIED_VOLUME_NOT_MEASURED"]}
    if _finite(truth.actual_volume_m3) is None or _finite(truth.actual_depth_mm) is None:
        # Defence in depth for the reconciler, which records the depth in the
        # water ledger: a missing measurement must never be booked as 0 mm.
        return {
            "status": "blocked",
            "blocking_reasons": ["AS_APPLIED_DEPTH_OR_VOLUME_UNDETERMINED"],
        }
    payload = {
        "event_type": "irrigation_as_applied.v1",
        "tenant_id": truth.tenant_id,
        "field_id": truth.field_id,
        "season_id": truth.season_id,
        "execution_plan_id": truth.execution_plan_id,
        "decision_id": truth.decision_id,
        "authorization_id": truth.authorization_id,
        "applied_volume_m3": truth.actual_volume_m3,
        "applied_depth_mm": truth.actual_depth_mm,
        "observed_at": truth.actual_end_at,
        "as_applied_digest": truth.as_applied_digest,
        "volume_quality": truth.volume_quality,
        "source": "measured_as_applied_truth",
    }
    payload["ledger_event_digest"] = _digest(payload)
    return {"status": "available", **payload}
