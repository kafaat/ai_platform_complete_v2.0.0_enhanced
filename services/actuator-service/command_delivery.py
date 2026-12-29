"""command_delivery.py — explicit delivery state for actuator commands (pure, no I/O).

Before this module a command row said ``sent`` the moment the broker accepted the publish
(QoS 1 = *broker* ack). Nothing recorded whether the **device** received and applied it, so
"sent" and "the valve moved" were indistinguishable in the log and in the HTTP status.

The state machine (only the listed edges exist; everything else is refused)::

    queued ──publish ok (real)────▶ published ──device ack "applied"──▶ device_acked
       │   ──publish ok (simulation)▶ simulated   ──device ack refusal──▶ device_rejected
       │   ──publish failed────────▶ publish_failed
       └──deadline passed──────────▶ expired ◀──deadline passed── published

``delivery_reason`` says what is known of the publish (ADR-0048, addendum 4):

    publish_failed  not_handed_to_broker          the broker was never given the message
    publish_failed  (none)                        written by an earlier version: may have been sent
    queued          publish_outcome_unknown       handed over, no confirmation: may have been sent
    queued          (none)                        on its way, or the process died: may have been sent
    expired         publication_unconfirmed       as the two above, past its ack deadline
    expired         no_device_ack_before_deadline the broker confirmed it, the device did not
    expired         ack_after_expiry              the device answered, too late to settle it: sent

* ``device_acked`` / ``device_rejected`` are reachable **only** from ``published`` and **only**
  with cause ``device_ack`` — i.e. a signed ack from the device that names this command id.
* A signed ``rejected`` ack does **not** settle the command. The firmware sends it both for an
  expired command and for a replay (``ctr <= last_ctr``), and a replay is exactly what a
  redelivered copy of an already-applied command produces when the first ``applied`` ack was
  lost (QoS 0). It cannot negate an earlier possible effect, so the command stays
  ``published``: a late ``applied`` ack still reaches ``device_acked``, otherwise the deadline
  makes it ``expired`` (outcome unknown).
* ``expired`` is reachable only with cause ``expiry`` after ``ack_deadline`` (bounded timeout).
* ``simulated`` is terminal: simulation never claims a device acknowledgement.

The same edges are enforced again by a database trigger (migration v238), so a code path that
bypasses this module cannot write an illegal transition either.
"""

from __future__ import annotations

import hashlib
import hmac
import sys
import uuid
from dataclasses import dataclass
from datetime import datetime, timedelta
from pathlib import Path

if str(Path(__file__).resolve().parent) not in sys.path:
    sys.path.insert(0, str(Path(__file__).resolve().parent))
import cmd_signing_v2 as _cs  # noqa: E402

QUEUED = "queued"
PUBLISHED = "published"
DEVICE_ACKED = "device_acked"
DEVICE_REJECTED = "device_rejected"
EXPIRED = "expired"
PUBLISH_FAILED = "publish_failed"
SIMULATED = "simulated"
UNTRACKED = "untracked"  # legacy rows written before v238 (delivery_state IS NULL)

STATES = frozenset(
    {QUEUED, PUBLISHED, DEVICE_ACKED, DEVICE_REJECTED, EXPIRED, PUBLISH_FAILED, SIMULATED}
)
TERMINAL = frozenset({DEVICE_ACKED, DEVICE_REJECTED, EXPIRED, PUBLISH_FAILED, SIMULATED})

CAUSE_PUBLISH = "publish"
CAUSE_DEVICE_ACK = "device_ack"
CAUSE_EXPIRY = "expiry"

# (from, to) -> the only cause allowed to drive that edge.
TRANSITIONS: dict[tuple[str, str], str] = {
    (QUEUED, PUBLISHED): CAUSE_PUBLISH,
    (QUEUED, SIMULATED): CAUSE_PUBLISH,
    (QUEUED, PUBLISH_FAILED): CAUSE_PUBLISH,
    (QUEUED, EXPIRED): CAUSE_EXPIRY,
    (PUBLISHED, DEVICE_ACKED): CAUSE_DEVICE_ACK,
    (PUBLISHED, DEVICE_REJECTED): CAUSE_DEVICE_ACK,
    (PUBLISHED, EXPIRED): CAUSE_EXPIRY,
}

# Ack timeout: bounded so a misconfiguration can neither expire instantly nor wait forever.
ACK_TIMEOUT_DEFAULT_SECONDS = 120.0
ACK_TIMEOUT_MIN_SECONDS = 5.0
ACK_TIMEOUT_MAX_SECONDS = 3600.0

# Firmware ``result`` vocabulary -> terminal device state, or ``None`` when the result does not
# establish the command's outcome. ``rejected`` is signed for both REJ_EXPIRED and REJ_REPLAY
# (esp32_mesh_gateway.ino) and the ack does not say which: a replay refusal of a redelivered
# copy says nothing about whether the first copy ran, so it must not finalize as a rejection.
ACK_RESULTS: dict[str, str | None] = {
    "applied": DEVICE_ACKED,
    "unknown_command": DEVICE_REJECTED,
    "rejected": None,
}
#: The message was handed to the broker and no confirmation came: it may have been delivered.
OUTCOME_UNKNOWN = "publish_outcome_unknown"
#: ``delivery_reason`` of ``publish_failed``: the broker was never given the message. Without this
#: reason the row is an earlier version's, which used the state for a lost confirmation as well.
NOT_HANDED_TO_BROKER = "not_handed_to_broker"
UNRESOLVED_ACK_REASON = "device_refusal_does_not_settle_outcome"

#: Why a dispatched command was refused before the broker could be given it: the first part (up to
#: a ``:``) of the reason in its ``failed`` receipt. The platform returns the water held for an OPEN
#: refused for one of these (ADR-0058 §10), so a reason belongs here only if it proves that this
#: attempt handed nothing over. Every other reason, ``OUTCOME_UNKNOWN`` first, keeps the water held.
NOTHING_SENT_REASONS = frozenset(
    {
        # the command itself (_plan_dispatch_execution), or a held one dropped from a full queue
        "invalid_command",
        "command_field_mismatch",
        "target_mismatch",
        "refused_risk",
        "unsupported_command",
        "killswitch_held_and_queue_full",
        "killswitch_unreadable_and_queue_full",
        # its device and the scoped kill switch (_validate_dispatch_device, _dispatch_items)
        "device_registry_unavailable",
        "device_registry_error",
        "device_not_found",
        "device_tenant_mismatch",
        "device_not_actuator",
        "device_field_mismatch",
        "device_not_online",
        "device_last_seen_missing",
        "device_telemetry_stale",
        "dispatch_field_unbound",
        "killswitch",
        # its turn in the queue: a command without a committed row of its own is never published
        # (_prepare_publication, record_command_queued)
        "invalid_command_id",
        "command_queue_unavailable",
        "claim_too_old",
        "duration_exceeds_plan_window",
        "superseded_by_close",
        "device_already_open",
        "earlier_close_unconfirmed",
    }
)


def proves_nothing_sent(receipt_payload: dict) -> bool:
    """Pure: does this ``failed`` receipt's reason prove that this attempt sent nothing?"""
    reason = receipt_payload.get("reason") or receipt_payload.get("device_validation")
    return isinstance(reason, str) and reason.partition(":")[0] in NOTHING_SENT_REASONS


class IllegalDeliveryTransition(ValueError):
    """A transition that is not an edge of the delivery state machine."""


def transition(current: str | None, target: str, *, cause: str) -> str:
    """Return ``target`` if ``current -> target`` is a legal edge driven by ``cause``."""
    required = TRANSITIONS.get((str(current), target))
    if required is None:
        raise IllegalDeliveryTransition(f"illegal_transition:{current}->{target}")
    if required != cause:
        raise IllegalDeliveryTransition(
            f"illegal_cause:{current}->{target} requires {required}, got {cause}"
        )
    return target


def resolve_ack_timeout(env_value: str | None) -> float:
    """Parse ``ACTUATOR_ACK_TIMEOUT_SECONDS``; invalid -> default, out of range -> clamped."""
    try:
        seconds = float(str(env_value).strip()) if env_value not in (None, "") else None
    except ValueError:
        seconds = None
    if seconds is None or seconds != seconds:  # NaN
        return ACK_TIMEOUT_DEFAULT_SECONDS
    return min(max(seconds, ACK_TIMEOUT_MIN_SECONDS), ACK_TIMEOUT_MAX_SECONDS)


def state_after_publish(sent: bool | None, actuator_mode: str) -> str:
    """Outcome of the publish step. Simulation is never ``published`` (no device will ack).

    ``None`` (outcome unknown) is not a failure: the command stays ``queued`` and its deadline
    makes it ``expired`` / ``publication_unconfirmed``. ``publish_failed`` therefore always means
    the message did not reach the broker.
    """
    if sent is None:
        return QUEUED
    if not sent:
        return PUBLISH_FAILED
    return PUBLISHED if actuator_mode == "real" else SIMULATED


def ack_deadline(start: datetime, timeout_seconds: float) -> datetime:
    return start + timedelta(seconds=float(timeout_seconds))


def new_command_id() -> str:
    """Correlation id carried on the wire (``id``) and echoed by the device ack."""
    return "cmd_" + uuid.uuid4().hex


def ack_signature(secret: str, command_id: str, device_id: str, result: str) -> str:
    """v1 (legacy) ack: HMAC-SHA256(secret, ``id|device|result``) — unflashed firmware only."""
    msg = f"{command_id}|{device_id}|{result}".encode()
    return hmac.new(secret.encode(), msg, hashlib.sha256).hexdigest()


def parse_ack_topic(topic: str) -> tuple[str, str] | None:
    """``sahool/<tenant-uuid>/actuator/<device>/ack`` -> (tenant, device), else ``None``.

    The topic is a lookup key only (anyone on the broker can publish any topic); trust comes
    from the signature and from the command row the tenant already owns.
    """
    parts = str(topic).split("/")
    if len(parts) != 5 or parts[0] != "sahool" or parts[2] != "actuator" or parts[4] != "ack":
        return None
    tenant, device = parts[1], parts[3]
    try:
        tenant = str(uuid.UUID(tenant))
    except ValueError:
        return None
    if not device:
        return None
    return tenant, device


def effective_state(row: dict, now: datetime) -> str:
    """Delivery state as of ``now``: a pending command past its deadline reads ``expired``."""
    state = row.get("delivery_state")
    if state is None:
        return UNTRACKED
    deadline = row.get("ack_deadline")
    if state in (QUEUED, PUBLISHED) and deadline is not None and now > deadline:
        return EXPIRED
    return str(state)


@dataclass(frozen=True)
class AckDecision:
    accepted: bool
    reason: str
    target: str | None = None  # state to persist (also set for a late ack -> expired)


def evaluate_ack(
    record: dict | None,
    ack: object,
    *,
    topic_tenant: str,
    topic_device: str,
    now: datetime,
    secret: str = "",
    device_key: str = "",
    legacy_v1: bool = False,
    publish_unrecorded: bool = False,
) -> AckDecision:
    """Decide what a device ack may do to the command ``record`` it names.

    ``record`` is the row looked up **under the topic tenant's RLS context** by command id, so
    a command of another tenant is simply ``None`` here: it is refused as unknown and nothing
    about the other tenant leaks.

    R-C2: a v2 ack (``"v": 2``) is verified with the device's derived key (``device_key``) over
    ``v2ack|tenant|device|id|result|ctr``, and its signed ``tenant`` must equal the topic tenant
    (and so the command row's). A v1 ack (shared ``secret``) is accepted only when the device is
    listed in ``ACTUATOR_LEGACY_V1_DEVICES`` (``legacy_v1``).

    ``publish_unrecorded``: the caller does not expect the publish of a queued command to be
    recorded any more (the broker's confirmation was lost). The device's signature over the
    command's own id then proves the publish, and the command counts as published. The caller
    records that edge before the one returned here.
    """
    if not isinstance(ack, dict):
        return AckDecision(False, "malformed_ack")
    command_id = ack.get("id")
    device = ack.get("device")
    result = ack.get("result")
    if not isinstance(command_id, str) or not command_id.strip():
        return AckDecision(False, "ack_without_command_id")
    if device != topic_device:
        return AckDecision(False, "ack_device_does_not_match_topic")
    if not isinstance(result, str) or result not in ACK_RESULTS:
        return AckDecision(False, f"unknown_ack_result:{result}")
    if ack.get("v") == _cs.PROTOCOL_VERSION:
        if not device_key:
            return AckDecision(False, "ack_signing_key_unset")
        if ack.get("tenant") != topic_tenant:
            return AckDecision(False, "ack_tenant_does_not_match_topic")
        if not _cs.verify_ack(device_key, ack):
            return AckDecision(False, "bad_ack_signature")
    else:
        if not legacy_v1:
            return AckDecision(False, "legacy_v1_ack_not_allowed")
        if not secret:
            return AckDecision(False, "ack_signing_secret_unset")
        sig = ack.get("sig")
        expected = ack_signature(secret, command_id, topic_device, result)
        if not isinstance(sig, str) or not sig.isascii() or not hmac.compare_digest(sig, expected):
            return AckDecision(False, "bad_ack_signature")
    if record is None:
        return AckDecision(False, "unknown_command")
    if str(record.get("tenant_id")) != topic_tenant:
        return AckDecision(False, "tenant_mismatch")
    if record.get("device_id") != topic_device:
        return AckDecision(False, "ack_device_does_not_match_command")
    if record.get("command_id") != command_id:
        return AckDecision(False, "ack_command_id_mismatch")
    target = ACK_RESULTS[result]
    current = record.get("delivery_state")
    # A row settled by an unresolved result before it stopped settling (``rejected`` ->
    # device_rejected) still recognises its own redelivery.
    recorded_as = target if target is not None else DEVICE_REJECTED
    if current == recorded_as and record.get("delivery_reason") == result:
        # Same authenticated receipt delivered again: preserve the original timestamps.
        return AckDecision(True, "already_recorded")
    if effective_state(record, now) == EXPIRED and current in (QUEUED, PUBLISHED):
        return AckDecision(False, "ack_after_expiry", target=EXPIRED)
    if current == QUEUED:
        if not publish_unrecorded:
            return AckDecision(False, "not_yet_published")
        current = transition(QUEUED, PUBLISHED, cause=CAUSE_PUBLISH)
    if target is None:
        if current == PUBLISHED:
            # Authentic, but not evidence of non-execution: leave the command pending.
            return AckDecision(False, UNRESOLVED_ACK_REASON)
        return AckDecision(False, f"illegal_transition:{current}->unresolved")
    try:
        transition(current, target, cause=CAUSE_DEVICE_ACK)
    except IllegalDeliveryTransition as exc:
        return AckDecision(False, str(exc))
    return AckDecision(True, result, target=target)


def _iso(value) -> str | None:
    return value.isoformat() if isinstance(value, datetime) else value


def delivery_view(row: dict, now: datetime) -> dict:
    """HTTP projection of one command's delivery state and its timestamps."""
    return {
        "command_id": row.get("command_id"),
        "delivery_state": effective_state(row, now),
        "delivery_reason": row.get("delivery_reason"),
        "queued_at": _iso(row.get("queued_at")),
        "published_at": _iso(row.get("published_at")),
        "ack_deadline": _iso(row.get("ack_deadline")),
        "device_acked_at": _iso(row.get("device_acked_at")),
        "device_rejected_at": _iso(row.get("device_rejected_at")),
        "expired_at": _iso(row.get("expired_at")),
    }
