"""Phase 9 autonomous farm OS runtime contracts.

This module advances SAHOOL from recommendation lifecycle to safe closed-loop
execution.  It is deliberately dependency-light: production adapters can bind
MQTT/Modbus/ISOBUS, PostGIS, NATS, model registries and feature stores behind
these deterministic contracts without changing the public shapes.
"""

from __future__ import annotations

import hashlib
import json
import math
from dataclasses import asdict, dataclass, field
from datetime import UTC, datetime
from enum import Enum
from statistics import mean
from sys import float_info
from typing import Any


def _now() -> str:
    return datetime.now(UTC).isoformat()


def _stable_id(value: Any, prefix: str) -> str:
    raw = json.dumps(value, sort_keys=True, default=str, ensure_ascii=False).encode("utf-8")
    return f"{prefix}_{hashlib.sha256(raw).hexdigest()[:12]}"


class AutonomyMode(str, Enum):
    SHADOW = "shadow"
    HUMAN_APPROVAL = "human_approval"
    SUPERVISED_AUTONOMY = "supervised_autonomy"
    FULL_AUTONOMY = "full_autonomy"


class ExecutionStatus(str, Enum):
    PLANNED = "planned"
    SAFETY_BLOCKED = "safety_blocked"
    DISPATCH_READY = "dispatch_ready"
    DISPATCHED = "dispatched"
    # Also where an acknowledged command stops when no measured delivery came
    # back: the device took the command, its effect is not verified.
    TELEMETRY_CONFIRMED = "telemetry_confirmed"
    EFFECT_VERIFIED = "effect_verified"
    # A fertilizer command whose distribution was not measured: an injector ack
    # and a reported rate do not show where the product went.
    DELIVERY_UNVERIFIED = "delivery_unverified"
    # Planned and dispatch-ready, but no device telemetry has come back yet.
    AWAITING_TELEMETRY = "awaiting_telemetry"
    LEARNING_CAPTURED = "learning_captured"
    FAILED = "failed"


@dataclass(frozen=True)
class SafetyGateResult:
    permitted: bool
    mode: str
    reasons: list[str]
    required_approval: bool
    max_authorized_effect: dict[str, Any]


@dataclass(frozen=True)
class ActuatorCommand:
    command_id: str
    recommendation_id: str
    field_id: str
    tenant_id: str | None
    actuator_type: str
    protocol: str
    target_id: str
    command: dict[str, Any]
    idempotency_key: str
    expires_at: str | None
    dry_run: bool


@dataclass(frozen=True)
class ExecutionPlan:
    execution_id: str
    recommendation_id: str
    source_state_id: str
    field_id: str
    tenant_id: str | None
    mode: str
    status: str
    safety_gate: dict[str, Any]
    commands: list[dict[str, Any]]
    verification_plan: dict[str, Any]
    created_at: str
    events: list[dict[str, Any]] = field(default_factory=list)


@dataclass(frozen=True)
class FeatureRecord:
    feature_id: str
    entity_type: str
    entity_id: str
    feature_set: str
    source_state_id: str | None
    event_time: str | None
    features: dict[str, Any]
    labels: dict[str, Any]
    quality: dict[str, Any]
    # Temporal lineage for the feature-store gate. Each value is copied from a
    # timestamp the runtime already carries; a missing one stays None and the
    # gate blocks the row instead of guessing.
    tenant_id: str | None = None
    source_version: str | None = None
    available_at: str | None = None
    ingested_at: str | None = None
    prediction_at: str | None = None


@dataclass(frozen=True)
class ModelVersion:
    model_id: str
    name: str
    task: str
    version: str
    status: str
    metrics: dict[str, float]
    training_feature_sets: list[str]
    created_at: str


# Fertilizer actions are not executable through this runtime: it has no product
# compatibility check, no irrigation-water analysis, no injector calibration and
# no nutrient/product basis for a rate, so a command would carry a dose nobody
# computed. The gate blocks them and the command builder refuses them.
FERTILIZER_ACTION_TYPES = frozenset({"fertigation", "fertilization", "nitrogen"})
FERTILIZER_ACTUATOR_TYPES = frozenset({"fertigation_controller"})
FERTILIZER_OPERATIONS = frozenset({"apply_fertilizer"})
FERTIGATION_NOT_ENABLED = "fertigation_not_enabled"


def _action_types(recommendation: dict[str, Any]) -> set[str]:
    decision = recommendation.get("decision") or {}
    found = set()
    for raw in (recommendation.get("action_type"), decision.get("action_type")):
        if isinstance(raw, str) and raw.strip():
            found.add(raw.strip().lower())
    return found


def is_fertilizer_command(command: dict[str, Any]) -> bool:
    """True for a command that would put fertilizer through equipment."""
    payload = command.get("command") or {}
    return command.get("actuator_type") in FERTILIZER_ACTUATOR_TYPES or (
        isinstance(payload, dict) and payload.get("operation") in FERTILIZER_OPERATIONS
    )


# Shared by the controller adapter and the raw planning/verification paths.
CONTROLLER_STOP_FLAGS = {
    "offline": "actuator_telemetry_offline",
    "manual_override": "manual_override_active",
    "emergency_stop": "emergency_stop_active",
    "e_stop": "emergency_stop_active",
    "estop": "emergency_stop_active",
    "power_loss": "power_loss",
    "dry_run": "dry_run",
    "overpressure": "overpressure",
    "simulated": "simulated_telemetry",
}
CONTROLLER_STOP_STATES = {**CONTROLLER_STOP_FLAGS, "fault": "actuator_fault"}


def _telemetry_stops(telemetry: dict[str, Any]) -> list[str]:
    """Any asserted or malformed stop signal prevents a positive decision."""
    reasons = [
        reason
        for name, reason in CONTROLLER_STOP_FLAGS.items()
        if telemetry.get(name, False) is not False
    ]
    # The controller adapter also reports normalized state and alarms.
    if telemetry.get("connection_status", "online") not in ("online", "connected"):
        reasons.append("actuator_telemetry_offline")
    alarms = telemetry.get("alarm_codes", ())
    if not isinstance(alarms, (list, tuple)) or alarms:
        reasons.append("controller_alarm")
    state = telemetry.get("operating_state", "unknown")
    if not isinstance(state, str) or not state.strip():
        reasons.append("invalid_operating_state")
    else:
        state = state.strip().lower()
        if state in CONTROLLER_STOP_STATES:
            reasons.append(CONTROLLER_STOP_STATES[state])
    return reasons


def evaluate_autonomy_safety_gate(
    recommendation: dict[str, Any],
    *,
    mode: AutonomyMode | str = AutonomyMode.HUMAN_APPROVAL,
    policy: dict[str, Any] | None = None,
    telemetry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Return a fail-closed safety decision for autonomous execution."""
    mode_value = AutonomyMode(mode).value
    policy = policy or {}
    telemetry = telemetry or {}
    reasons: list[str] = []

    if recommendation.get("status") not in {"approved", "verified"}:
        reasons.append("recommendation_not_approved")
    if recommendation.get("evidence", {}).get("dispatch_block_reason"):
        reasons.append("upstream_guardrail_blocked")
    reasons.extend(_telemetry_stops(telemetry))
    if telemetry.get("fault") is not None:
        reasons.append("actuator_fault")
    limit = policy.get("max_risk_score", 0.35)
    risk = recommendation.get("decision", {}).get("risk_score", 0.0)
    if not all(type(v) in (int, float) and 0 <= v <= 1 for v in (limit, risk)):
        reasons.append("invalid_risk_score")
    elif risk > limit:
        reasons.append("risk_score_exceeds_policy")
    if mode_value == AutonomyMode.SHADOW.value:
        reasons.append("shadow_mode_no_dispatch")
    if _action_types(recommendation) & FERTILIZER_ACTION_TYPES:
        reasons.append(FERTIGATION_NOT_ENABLED)
    if (
        mode_value == AutonomyMode.FULL_AUTONOMY.value
        and policy.get("full_autonomy_enabled") is not True
    ):
        reasons.append("full_autonomy_not_enabled_for_tenant")

    required_approval = mode_value in {
        AutonomyMode.HUMAN_APPROVAL.value,
        AutonomyMode.SUPERVISED_AUTONOMY.value,
    }
    if (
        required_approval
        and recommendation.get("decision", {}).get("operator_approved") is not True
    ):
        reasons.append("operator_approval_required")

    permitted = len(reasons) == 0
    gate = SafetyGateResult(
        permitted=permitted,
        mode=mode_value,
        reasons=sorted(set(reasons)),
        required_approval=required_approval,
        max_authorized_effect={
            "water_mm": policy.get("max_water_mm", 25),
            "fertilizer_kg_ha": policy.get("max_fertilizer_kg_ha", 80),
            "spray_area_ha": policy.get("max_spray_area_ha", 50),
        },
    )
    return asdict(gate)


def build_actuator_commands(
    recommendation: dict[str, Any],
    *,
    actuator_registry: dict[str, Any] | None = None,
    dry_run: bool = False,
) -> list[dict[str, Any]]:
    """Map approved recommendations to idempotent actuator commands."""
    decision = recommendation.get("decision", {})
    action_type = recommendation.get("action_type") or decision.get("action_type") or "advisory"
    actuator_registry = actuator_registry or {}
    field_id = str(recommendation.get("field_id"))
    target = actuator_registry.get(field_id, {})
    protocol = target.get("protocol", "manual_work_order")
    target_id = target.get("target_id", f"field:{field_id}")

    payload: dict[str, Any]
    actuator_type = "work_order"
    if action_type in {"irrigation", "irrigate", "water"}:
        actuator_type = "pivot_or_valve"
        payload = {
            "operation": "apply_irrigation",
            "water_mm": float(decision.get("water_mm", decision.get("amount_mm", 8.0) or 8.0)),
        }
    elif str(action_type).strip().lower() in FERTILIZER_ACTION_TYPES:
        # No default rate and no fertigation command: see FERTILIZER_ACTION_TYPES.
        raise ValueError(f"{FERTIGATION_NOT_ENABLED}: action_type={action_type!r}")
    elif action_type in {"spraying", "spray"}:
        actuator_type = "sprayer_task"
        payload = {
            "operation": "create_spray_task",
            "product": decision.get("product", "unspecified"),
            "area_ha": decision.get("area_ha"),
        }
    else:
        payload = {
            "operation": "create_manual_task",
            "action_type": action_type,
            "summary": decision.get("summary"),
        }

    material = {
        "rec": recommendation.get("recommendation_id"),
        "target": target_id,
        "payload": payload,
    }
    command = ActuatorCommand(
        command_id=_stable_id(material, "cmd"),
        recommendation_id=str(recommendation.get("recommendation_id")),
        field_id=field_id,
        tenant_id=recommendation.get("tenant_id"),
        actuator_type=actuator_type,
        protocol=protocol,
        target_id=target_id,
        command=payload,
        idempotency_key=_stable_id(material, "idem"),
        expires_at=None,
        dry_run=dry_run,
    )
    return [asdict(command)]


def plan_closed_loop_execution(
    recommendation: dict[str, Any],
    *,
    mode: AutonomyMode | str = AutonomyMode.HUMAN_APPROVAL,
    policy: dict[str, Any] | None = None,
    telemetry: dict[str, Any] | None = None,
    actuator_registry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Create a safe observe→decide→dispatch→verify→learn execution plan."""
    gate = evaluate_autonomy_safety_gate(
        recommendation, mode=mode, policy=policy, telemetry=telemetry
    )
    commands = (
        []
        if not gate["permitted"]
        else build_actuator_commands(recommendation, actuator_registry=actuator_registry)
    )
    status = (
        ExecutionStatus.DISPATCH_READY.value
        if gate["permitted"]
        else ExecutionStatus.SAFETY_BLOCKED.value
    )
    plan = ExecutionPlan(
        execution_id=_stable_id(
            {"rec": recommendation.get("recommendation_id"), "gate": gate, "commands": commands},
            "exec",
        ),
        recommendation_id=str(recommendation.get("recommendation_id")),
        source_state_id=str(recommendation.get("source_state_id")),
        field_id=str(recommendation.get("field_id")),
        tenant_id=recommendation.get("tenant_id"),
        mode=AutonomyMode(mode).value,
        status=status,
        safety_gate=gate,
        commands=commands,
        verification_plan={
            "telemetry_required": True,
            "remote_sensing_followup_days": [3, 7, 14],
            "success_metrics": ["operation_completed", "target_applied", "field_response"],
            "fail_closed": True,
        },
        created_at=_now(),
        events=[{"status": status, "occurred_at": _now(), "reasons": gate["reasons"]}],
    )
    return asdict(plan)


def verify_execution_effect(
    execution_plan: dict[str, Any],
    *,
    telemetry: dict[str, Any],
    before_state: dict[str, Any] | None = None,
    after_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Verify command completion and agronomic response."""
    commands = execution_plan.get("commands", [])
    command_ids = {c.get("command_id") for c in commands}
    acknowledgements = set(telemetry.get("acknowledged_command_ids", []))
    completed = bool(command_ids) and command_ids.issubset(acknowledgements)
    applied = telemetry.get("applied", {})

    before_truths = (
        (before_state or {}).get("state", before_state or {}).get("operational_truths", {})
        if before_state
        else {}
    )
    after_truths = (
        (after_state or {}).get("state", after_state or {}).get("operational_truths", {})
        if after_state
        else {}
    )
    ndvi_delta = None
    try:
        ndvi_delta = float(after_truths.get("ndvi", 0)) - float(before_truths.get("ndvi", 0))
    except Exception:
        ndvi_delta = None

    measured = _measured_values(applied)
    fertilizer = any(is_fertilizer_command(c) for c in commands)
    distributed = _has_distribution_evidence(telemetry.get("distribution_evidence"))
    unverified: list[str] = []
    stops = _telemetry_stops(telemetry)
    fault = telemetry.get("fault")
    if stops and fault is None:
        fault = stops[0]
    if fault is not None or not completed:
        status = ExecutionStatus.FAILED.value
    elif not measured:
        # An acknowledgement says the device took the command, not that it acted.
        status = ExecutionStatus.TELEMETRY_CONFIRMED.value
        unverified.append("acknowledgement_without_measured_application")
    elif fertilizer and not distributed:
        status = ExecutionStatus.DELIVERY_UNVERIFIED.value
        unverified.append("fertilizer_distribution_not_measured")
    else:
        status = ExecutionStatus.EFFECT_VERIFIED.value
    return {
        "verification_id": _stable_id(
            {"exec": execution_plan.get("execution_id"), "telemetry": telemetry}, "ver"
        ),
        "execution_id": execution_plan.get("execution_id"),
        "recommendation_id": execution_plan.get("recommendation_id"),
        "status": status,
        "operation_completed": completed and fault is None,
        "unverified_reasons": unverified,
        "target_applied": applied,
        "field_response": {
            "ndvi_delta": ndvi_delta,
            "after_status": after_truths.get("effective_status"),
        },
        "fault": fault,
        "verified_at": _now(),
    }


# A measured application is a POSITIVE amount of a quantity that describes applying something.
# Any finite number used to count ("water_mm": 0, "battery_pct": 87, "rssi": -60 all passed),
# so a zero or an unrelated reading turned an acknowledgement into EFFECT_VERIFIED.
APPLICATION_MEASUREMENT_KEYS = frozenset(
    {
        "water_mm",
        "applied_mm",
        "applied_depth_mm",
        "volume_m3",
        "applied_volume_m3",
        "volume_l",
        "flow_lps",
        "flow_m3h",
        "rate_kg_ha",
        "rate_l_ha",
        "product_kg",
        "product_l",
        "sprayed_area_ha",
    }
)


def _measured_values(applied: Any) -> dict[str, float]:
    """Positive, finite application amounts in an ``applied`` report.

    Only quantities that describe an application count, and only when greater than zero:
    flags, counters, diagnostics and a zero amount are not evidence that anything was applied.
    """
    if not isinstance(applied, dict) or applied.get("simulated"):
        return {}
    out: dict[str, float] = {}
    for k, v in applied.items():
        if str(k) not in APPLICATION_MEASUREMENT_KEYS:
            continue
        if isinstance(v, bool) or not isinstance(v, (int, float)):
            continue
        value = float(v)
        if math.isfinite(value) and value > 0.0:
            out[str(k)] = value
    return out


def _has_distribution_evidence(evidence: Any) -> bool:
    """Measured fertilizer distribution: a named method and a measured rate.

    An injector acknowledgement or a controller-reported set-point is not this;
    it needs e.g. a flow-weighted injected mass or downstream EC sampling.
    """
    if not isinstance(evidence, dict) or evidence.get("simulated"):
        return False
    method = evidence.get("method")
    rate = evidence.get("measured_rate_kg_ha")
    return (
        isinstance(method, str)
        and bool(method.strip())
        and isinstance(rate, (int, float))
        and not isinstance(rate, bool)
        and math.isfinite(float(rate))
        and float(rate) > 0
    )


def flatten_feature_record(
    *,
    entity_type: str,
    entity_id: str,
    feature_set: str,
    source_state_id: str | None,
    features: dict[str, Any],
    labels: dict[str, Any] | None = None,
    lineage: dict[str, str | None] | None = None,
) -> dict[str, Any]:
    lineage = lineage or {}
    numeric_values = [
        float(v)
        for v in features.values()
        if isinstance(v, (int, float)) and math.isfinite(float(v))
    ]
    quality = {
        "feature_count": len(features),
        "numeric_feature_count": len(numeric_values),
        "missing_count": sum(1 for v in features.values() if v is None),
        "mean_numeric_value": mean(numeric_values) if numeric_values else None,
    }
    rec = FeatureRecord(
        feature_id=_stable_id(
            {
                "tenant": lineage.get("tenant_id"),
                "entity_type": entity_type,
                "entity": entity_id,
                "state": source_state_id,
                "event_time": lineage.get("event_time"),
                "set": feature_set,
                "features": features,
                "labels": labels or {},
            },
            "feat",
        ),
        entity_type=entity_type,
        entity_id=entity_id,
        feature_set=feature_set,
        source_state_id=source_state_id,
        event_time=lineage.get("event_time"),
        features=dict(features),
        labels=labels or {},
        quality=quality,
        tenant_id=lineage.get("tenant_id"),
        source_version=lineage.get("source_version"),
        available_at=lineage.get("available_at"),
        ingested_at=lineage.get("ingested_at"),
        prediction_at=lineage.get("prediction_at"),
    )
    return asdict(rec)


def _stamp(value: Any) -> str | None:
    """A recorded timestamp as given, or None; ``str(None)`` is not a time."""
    if isinstance(value, str) and value.strip() and value.strip() != "None":
        return value
    return None


def runtime_feature_lineage(
    canonical_runtime: dict[str, Any], *, decision_at: str | None = None
) -> dict[str, str | None]:
    """Temporal lineage of a canonical-runtime feature row, from recorded times only.

    - ``event_time``: the canonical state's own valid time, ``state.as_of_time``
      when the state carries one, else the envelope's ``generated_at``. The state
      records each signal's ``observed_at`` in ``signal_observations`` (UTC, covered
      by ``state_id``), but a row mixes several signals, so no single observation
      time stands for the row and none is claimed earlier than the state.
    - ``available_at``: the envelope's ``generated_at``: the state existed then.
    - ``ingested_at``: the runtime payload's ``created_at``: when the platform
      assembled these features into the runtime.
    - ``prediction_at``: ``decision_at``, the time of the decision the features fed
      (the execution plan's ``created_at`` in a phase 9 cycle).
    - ``tenant_id`` and ``source_version`` come from the envelope (the state id
      is a digest of the state, its schema and its fusion strategy version).

    Nothing here reads the clock: a time the runtime does not record stays None,
    and the feature-store gate blocks the row.
    """
    state = canonical_runtime.get("canonical_state") or {}
    inner = state.get("state") if isinstance(state.get("state"), dict) else {}
    recommendation = canonical_runtime.get("recommendation_lifecycle") or {}
    state_id = state.get("state_id")
    generated = _stamp(state.get("generated_at"))
    source_version = None
    if isinstance(state_id, str) and state_id.strip():
        source_version = "canonical_field_state/{}/{}/{}".format(
            state.get("schema_version") or "unknown",
            state.get("fusion_strategy_version") or "unknown",
            state_id,
        )
    return {
        "tenant_id": state.get("tenant_id") or recommendation.get("tenant_id"),
        "source_version": source_version,
        "event_time": _stamp(inner.get("as_of_time")) or generated,
        "available_at": generated,
        "ingested_at": _stamp(canonical_runtime.get("created_at")),
        "prediction_at": _stamp(decision_at),
    }


def build_feature_store_batch(
    *,
    canonical_runtime: dict[str, Any],
    execution_verification: dict[str, Any] | None = None,
    outcome_feedback: dict[str, Any] | None = None,
    decision_at: str | None = None,
) -> list[dict[str, Any]]:
    """Create online/offline feature store candidate records.

    Each record carries the lineage from ``runtime_feature_lineage``; pass the
    decision time the features fed as ``decision_at``.
    """
    twin = canonical_runtime.get("digital_twin_view", {})
    phase6 = canonical_runtime.get("phase6_runtime_inputs", {})
    state = canonical_runtime.get("canonical_state", {})
    features = dict(phase6.get("features", {}))
    features.update(
        {
            "confidence": state.get("state", {}).get("confidence"),
            "limitation_count": len(twin.get("limitations", []) or []),
        }
    )
    labels: dict[str, Any] = {}
    if execution_verification:
        labels["operation_completed"] = execution_verification.get("operation_completed")
        labels["effect_status"] = execution_verification.get("status")
    if outcome_feedback:
        labels.update(outcome_feedback.get("outcome_metrics", {}))
    return [
        flatten_feature_record(
            entity_type="field",
            entity_id=str(twin.get("field_id") or state.get("field_id")),
            feature_set="canonical_field_runtime_v1",
            source_state_id=state.get("state_id"),
            features=features,
            labels=labels,
            lineage=runtime_feature_lineage(canonical_runtime, decision_at=decision_at),
        )
    ]


def register_model_version(
    *,
    name: str,
    task: str,
    version: str,
    metrics: dict[str, float],
    training_feature_sets: list[str],
    promote_thresholds: dict[str, float] | None = None,
) -> dict[str, Any]:
    promote_thresholds = promote_thresholds or {}
    status = "candidate"
    if all(float(metrics.get(k, -(10**9))) >= float(v) for k, v in promote_thresholds.items()):
        status = "champion"
    model = ModelVersion(
        model_id=_stable_id(
            {"name": name, "task": task, "version": version, "metrics": metrics}, "mdl"
        ),
        name=name,
        task=task,
        version=version,
        status=status,
        metrics=metrics,
        training_feature_sets=training_feature_sets,
        created_at=_now(),
    )
    return asdict(model)


def assign_experiment_variant(
    *, entity_id: str, experiment_key: str, variants: list[str]
) -> dict[str, Any]:
    if not variants:
        raise ValueError("variants must not be empty")
    bucket = int(hashlib.sha256(f"{experiment_key}:{entity_id}".encode()).hexdigest()[:8], 16)
    variant = variants[bucket % len(variants)]
    return {
        "assignment_id": _stable_id(
            {"entity": entity_id, "experiment": experiment_key, "variant": variant}, "exp"
        ),
        "entity_id": entity_id,
        "experiment_key": experiment_key,
        "variant": variant,
        "bucket": bucket % 10000,
        "assigned_at": _now(),
    }


# --- Phase 9 production hardening: event sourcing, replay and closed-loop verification ---

PHASE9_EVENT_TRANSITIONS = {
    "DecisionIssued": ExecutionStatus.PLANNED.value,
    "DecisionBlocked": ExecutionStatus.SAFETY_BLOCKED.value,
    "DispatchReady": ExecutionStatus.DISPATCH_READY.value,
    "CommandDispatched": ExecutionStatus.DISPATCHED.value,
    "TelemetryAcknowledged": ExecutionStatus.TELEMETRY_CONFIRMED.value,
    "ExecutionVerified": ExecutionStatus.EFFECT_VERIFIED.value,
    "DeliveryUnverified": ExecutionStatus.DELIVERY_UNVERIFIED.value,
    "ExecutionFailed": ExecutionStatus.FAILED.value,
    "ManualOverride": ExecutionStatus.SAFETY_BLOCKED.value,
}


def build_autonomy_event(
    *,
    event_type: str,
    aggregate_id: str,
    tenant_id: str | None = None,
    field_id: str | None = None,
    payload: dict[str, Any] | None = None,
    sequence: int | None = None,
) -> dict[str, Any]:
    """Create a deterministic append-only event for autonomy replay/audit."""
    body = payload or {}
    event = {
        "event_id": _stable_id(
            {"type": event_type, "aggregate": aggregate_id, "seq": sequence, "payload": body}, "evt"
        ),
        "event_type": event_type,
        "aggregate_type": "autonomous_execution",
        "aggregate_id": aggregate_id,
        "tenant_id": tenant_id,
        "field_id": field_id,
        "sequence": sequence,
        "payload": body,
        "occurred_at": _now(),
        "schema_version": "phase9.event.v2",
    }
    return event


def event_source_execution_plan(plan: dict[str, Any]) -> list[dict[str, Any]]:
    """Emit the minimal event stream needed to reconstruct an execution plan."""
    aggregate_id = str(plan.get("execution_id"))
    tenant_id = plan.get("tenant_id")
    field_id = plan.get("field_id")
    events = [
        build_autonomy_event(
            event_type="DecisionIssued",
            aggregate_id=aggregate_id,
            tenant_id=tenant_id,
            field_id=field_id,
            payload={
                "recommendation_id": plan.get("recommendation_id"),
                "source_state_id": plan.get("source_state_id"),
                "mode": plan.get("mode"),
                "status": plan.get("status"),
                "safety_gate": plan.get("safety_gate"),
            },
            sequence=1,
        )
    ]
    status = plan.get("status")
    events.append(
        build_autonomy_event(
            event_type="DispatchReady"
            if status == ExecutionStatus.DISPATCH_READY.value
            else "DecisionBlocked",
            aggregate_id=aggregate_id,
            tenant_id=tenant_id,
            field_id=field_id,
            payload={
                "status": status,
                "reasons": (plan.get("safety_gate") or {}).get("reasons", []),
            },
            sequence=2,
        )
    )
    for offset, cmd in enumerate(plan.get("commands") or [], start=3):
        events.append(
            build_autonomy_event(
                event_type="CommandDispatched",
                aggregate_id=aggregate_id,
                tenant_id=tenant_id,
                field_id=field_id,
                payload={
                    "command_id": cmd.get("command_id"),
                    "protocol": cmd.get("protocol"),
                    "target_id": cmd.get("target_id"),
                    "dry_run": cmd.get("dry_run"),
                },
                sequence=offset,
            )
        )
    return events


def replay_autonomy_events(events: list[dict[str, Any]]) -> dict[str, Any]:
    """Rebuild current execution state from ordered Phase 9 events."""
    ordered = sorted(
        events,
        key=lambda e: (
            e.get("sequence") is None,
            e.get("sequence") or 0,
            e.get("occurred_at") or "",
        ),
    )
    state: dict[str, Any] = {"status": ExecutionStatus.PLANNED.value, "commands": [], "history": []}
    for event in ordered:
        etype = event.get("event_type")
        payload = event.get("payload") or {}
        state["aggregate_id"] = event.get("aggregate_id", state.get("aggregate_id"))
        state["tenant_id"] = event.get("tenant_id", state.get("tenant_id"))
        state["field_id"] = event.get("field_id", state.get("field_id"))
        if "recommendation_id" in payload:
            state["recommendation_id"] = payload.get("recommendation_id")
        if etype in PHASE9_EVENT_TRANSITIONS:
            state["status"] = PHASE9_EVENT_TRANSITIONS[etype]
        if etype == "CommandDispatched":
            state.setdefault("commands", []).append(payload)
        if etype == "ExecutionVerified":
            state["verification"] = payload
        if etype == "ManualOverride":
            state["manual_override"] = payload
        state.setdefault("history", []).append(
            {
                "event_type": etype,
                "sequence": event.get("sequence"),
                "occurred_at": event.get("occurred_at"),
            }
        )
    state["replay_id"] = _stable_id(
        {"events": [e.get("event_id") for e in ordered], "status": state.get("status")}, "replay"
    )
    return state


_VERIFICATION_EVENT_BY_STATUS = {
    ExecutionStatus.EFFECT_VERIFIED.value: "ExecutionVerified",
    ExecutionStatus.FAILED.value: "ExecutionFailed",
    ExecutionStatus.DELIVERY_UNVERIFIED.value: "DeliveryUnverified",
}
# Only these outcomes are labels a model may learn from.
_LABEL_STATUSES = frozenset({ExecutionStatus.EFFECT_VERIFIED.value, ExecutionStatus.FAILED.value})


def run_command_verification_loop(
    execution_plan: dict[str, Any],
    *,
    telemetry_frames: list[dict[str, Any]],
    before_state: dict[str, Any] | None = None,
    after_state: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Closed-loop command verification using ack, sensor evidence and outcome state."""
    aggregate_id = str(execution_plan.get("execution_id"))
    command_ids = [c.get("command_id") for c in execution_plan.get("commands", [])]
    acked: set[str] = set()
    faults: list[str] = []
    sensor_evidence: dict[str, Any] = {
        "flow_rate": [],
        "pressure": [],
        "power_current": [],
        "soil_moisture_delta": [],
    }
    distribution_evidence: dict[str, Any] | None = None
    for frame in telemetry_frames:
        faults.extend(_telemetry_stops(frame))
        if frame.get("simulated", False) is not False:
            continue
        acked.update(frame.get("acknowledged_command_ids", []) or [])
        if _has_distribution_evidence(frame.get("distribution_evidence")):
            distribution_evidence = frame.get("distribution_evidence")
        if frame.get("fault") is not None:
            faults.append(str(frame.get("fault")))
        for key in sensor_evidence:
            value = frame.get(key)
            if type(value) in (int, float) and -float_info.max <= value <= float_info.max:
                sensor_evidence[key].append(float(value))
    ack_complete = bool(command_ids) and set(command_ids).issubset(acked)
    sensor_ok = (
        any(sensor_evidence[k] for k in ("flow_rate", "pressure", "power_current"))
        or not command_ids
    )
    verification = verify_execution_effect(
        execution_plan,
        telemetry={
            "acknowledged_command_ids": list(acked),
            "applied": {"sensor_ok": sensor_ok},
            "fault": faults[0] if faults else None,
            "distribution_evidence": distribution_evidence,
        },
        before_state=before_state,
        after_state=after_state,
    )
    # Pressure and pump current say the system ran; only measured flow says water
    # was delivered, and only measured distribution says fertilizer was.
    delivered = any(v > 0 for v in sensor_evidence["flow_rate"])
    fertilizer = any(is_fertilizer_command(c) for c in execution_plan.get("commands", []))
    unverified: list[str] = []
    if faults or not ack_complete:
        status = ExecutionStatus.FAILED.value
    elif fertilizer and distribution_evidence is None:
        status = ExecutionStatus.DELIVERY_UNVERIFIED.value
        unverified.append("fertilizer_distribution_not_measured")
    elif not fertilizer and not delivered:
        status = ExecutionStatus.TELEMETRY_CONFIRMED.value
        unverified.append("no_measured_flow")
    else:
        status = ExecutionStatus.EFFECT_VERIFIED.value
    verification.update(
        {
            "status": status,
            "unverified_reasons": unverified,
            "delivery_measured": delivered,
            "ack_complete": ack_complete,
            "sensor_ok": sensor_ok,
            "faults": faults,
            "sensor_summary": {k: (mean(v) if v else None) for k, v in sensor_evidence.items()},
            "closed_loop": True,
        }
    )
    events = [
        build_autonomy_event(
            event_type="TelemetryAcknowledged",
            aggregate_id=aggregate_id,
            tenant_id=execution_plan.get("tenant_id"),
            field_id=execution_plan.get("field_id"),
            payload={"acked": sorted(acked)},
            sequence=90,
        )
    ]
    terminal = _VERIFICATION_EVENT_BY_STATUS.get(status)
    if terminal is not None:
        events.append(
            build_autonomy_event(
                event_type=terminal,
                aggregate_id=aggregate_id,
                tenant_id=execution_plan.get("tenant_id"),
                field_id=execution_plan.get("field_id"),
                payload=verification,
                sequence=100,
            )
        )
    return {
        "verification": verification,
        "events": events,
        "replayed_state": replay_autonomy_events(
            event_source_execution_plan(execution_plan) + events
        ),
    }


def run_phase9_autonomy_cycle(
    *,
    canonical_runtime: dict[str, Any],
    mode: AutonomyMode | str = AutonomyMode.HUMAN_APPROVAL,
    policy: dict[str, Any] | None = None,
    telemetry: dict[str, Any] | None = None,
    actuator_registry: dict[str, Any] | None = None,
) -> dict[str, Any]:
    recommendation = canonical_runtime.get("recommendation_lifecycle", {})
    plan = plan_closed_loop_execution(
        recommendation,
        mode=mode,
        policy=policy,
        telemetry=telemetry,
        actuator_registry=actuator_registry,
    )
    verification = None
    if plan.get("status") == ExecutionStatus.DISPATCH_READY.value:
        observed = telemetry or {}
        if observed.get("acknowledged_command_ids"):
            verification = verify_execution_effect(plan, telemetry=observed)
        else:
            # Nothing has come back from the equipment: no acknowledgement is
            # synthesized and nothing is verified.
            verification = {
                "verification_id": None,
                "execution_id": plan.get("execution_id"),
                "recommendation_id": plan.get("recommendation_id"),
                "status": ExecutionStatus.AWAITING_TELEMETRY.value,
                "operation_completed": None,
                "unverified_reasons": ["no_device_acknowledgement"],
                "target_applied": {},
                "field_response": {},
                "fault": None,
                "verified_at": None,
            }
    labelled = (
        verification
        if verification is not None and verification.get("status") in _LABEL_STATUSES
        else None
    )
    features = build_feature_store_batch(
        canonical_runtime=canonical_runtime,
        execution_verification=labelled,
        decision_at=plan.get("created_at"),
    )
    event_stream = event_source_execution_plan(plan)
    terminal = _VERIFICATION_EVENT_BY_STATUS.get((verification or {}).get("status"))
    if terminal is not None:
        event_stream.append(
            build_autonomy_event(
                event_type=terminal,
                aggregate_id=str(plan.get("execution_id")),
                tenant_id=plan.get("tenant_id"),
                field_id=plan.get("field_id"),
                payload=verification,
                sequence=100,
            )
        )
    return {
        "phase": "phase9_autonomous_farm_os",
        "cycle_id": _stable_id(
            {"runtime": canonical_runtime.get("runtime_id"), "plan": plan.get("execution_id")},
            "auto",
        ),
        "execution_plan": plan,
        "verification": verification,
        "event_stream": event_stream,
        "replayed_state": replay_autonomy_events(event_stream),
        "feature_store_batch": features,
        "learning_ready": bool(
            features
            and verification is not None
            and verification.get("status") == ExecutionStatus.EFFECT_VERIFIED.value
        ),
        "created_at": _now(),
    }
