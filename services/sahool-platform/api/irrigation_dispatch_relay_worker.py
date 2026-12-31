"""IRR-F01 Gate B-delivery Slice B-d2-live — the reservation-dispatch relay worker.

The last live hop of Gate B-delivery: subscribe to the reservation dispatch events the existing
``OutboxWorker`` publishes to NATS (``irrigation.reservation.dispatch_requested`` / ``_failed``),
map each delivered envelope with the PURE mapper (``build_reservation_dispatch_ingest``, below), and
POST it to decision-service's durable inbox (``POST /v1/reservation-dispatch-intents``, migration 027).

Boundaries this worker MUST preserve (the delivery≠fulfillment contract locked by
``tests/irrigation/test_gate_b_dispatch_relay_and_contract.py``):
  * it performs NO fulfillment — it never derives or creates an execution_request; it only relays
    a delivery to the inbox, which records it (dedup on ``source_event_id``) and stops there;
  * it is idempotent-safe — the sink dedups, so a redelivered event is a no-op; the relay may
    safely re-POST;
  * it is DEFAULT-OFF behind ``FEATURE_RESERVATION_DISPATCH_RELAY`` — with the flag unset the
    worker never runs, so events simply rest in the outbox (honest, no silent side effects).

Durability of the NATS hop (RELAY-CORE-NATS-LOSES-DISPATCH-INTENT-01, audit 2026-11-01 A6): the
outbox publishes with ``js.publish`` and marks the row published on the PubAck, so it never
re-publishes. A core-NATS subscription therefore lost the intent for good on a 503/502 or while the
worker was down. The relay now binds one JetStream durable push consumer per subject with manual
ack: ``ack`` only after the inbox settled the delivery, ``nak(delay)`` on a retryable failure (5xx,
transport, handler exception) so JetStream redelivers, and ``term`` only for a permanent refusal
(malformed/unmappable event, 4xx validation). The inbox dedups on ``source_event_id``, so
redelivery stays a no-op. The message→ingest→POST core here is pure and unit-tested.
"""

from __future__ import annotations

import asyncio
import json
import logging
import os
import re
import time
from collections.abc import Awaitable, Callable, Mapping
from typing import Any

from decision_service_client import decision_service_headers, decision_service_url
from worker_heartbeat import HeartbeatState

logger = logging.getLogger("sahool.irrigation.dispatch_relay")

# The only reservation dispatch events the inbox accepts (mirrors migration 027's CHECK).
SUPPORTED_DISPATCH_EVENTS = frozenset(
    {
        "irrigation.reservation.dispatch_requested",
        "irrigation.reservation.dispatch_failed",
    }
)

RELAY_FLAG = "FEATURE_RESERVATION_DISPATCH_RELAY"
# WORKERS-INHERIT-AN-HTTP-HEALTHCHECK-THEY-CANNOT-ANSWER-01: the platform image's Dockerfile
# HEALTHCHECK curls :8000/healthz, which this worker never serves — so it read as unhealthy
# forever. The heartbeat below is what `python -m api.worker_heartbeat check --worker
# reservation-dispatch-relay` reads from compose. The relay is event-driven, so the beat is
# time-based (every IDLE_BEAT_SECONDS while waiting) plus one per handled message; `--max-age`
# in compose must exceed IDLE_BEAT_SECONDS.
WORKER_NAME = "reservation-dispatch-relay"
IDLE_BEAT_SECONDS = 60.0
INITIAL_CONNECT_TIMEOUT_SECONDS = 10.0
INGEST_PATH = "/v1/reservation-dispatch-intents"
# Subjects the outbox publishes reservation dispatch events on (sahool.events.<event_type>).
DEFAULT_SUBJECTS = tuple(f"sahool.events.{e}" for e in sorted(SUPPORTED_DISPATCH_EVENTS))

# JetStream durable consumers (one per subject — a durable binds exactly one subscription). The
# names are pinned in nats/nats.conf for this identity; changing the base needs a matching grant.
DURABLE_BASE = "reservation-dispatch-relay-v1"
SUBJECT_PREFIX = "sahool.events."
_DURABLE_UNSAFE = re.compile(r"[^A-Za-z0-9_-]+")
# Reply inbox under this worker's own identity (nats/nats.conf denies the shared `_INBOX.>`).
INBOX_PREFIX = "_INBOX_sahool-reservation-dispatch-relay-worker"
NAK_DELAY_SECONDS = 15.0
# Bounded redelivery + dead letter: a retryable failure is nak'ed with a delay doubling from
# NAK_DELAY_SECONDS to NAK_MAX_DELAY_SECONDS (keyed on JetStream's ``num_delivered``); on the
# MAX_DELIVERIES-th delivery, and before any ``term``, the original envelope and the reason
# are published to DLQ_SUBJECT. A failed dead-letter publish keeps the message (nak) instead
# of dropping it. 20 deliveries span roughly three and a half hours of inbox outage.
DLQ_SUBJECT = "sahool.dlq.irrigation_dispatch_relay"
MAX_DELIVERIES = 20
NAK_MAX_DELAY_SECONDS = 900.0
# Server-side backstop on consumers this relay creates (an existing durable keeps its stored
# config); a few above MAX_DELIVERIES so a failed last dead-letter publish is retried.
CONSUMER_MAX_DELIVER = MAX_DELIVERIES + 3
# Inbox refusals that a redelivery cannot fix (bad body / unknown route / conflicting duplicate).
_PERMANENT_STATUSES = frozenset({400, 404, 409, 410, 422})

# A POST result the sink treats as a settled delivery: 200 (recorded or duplicate) — the inbox is
# idempotent, so a duplicate is success, not an error.
_SETTLED_STATUSES = frozenset({200, 201})

PostFn = Callable[[str | None, dict[str, Any]], Awaitable[tuple[int, Any]]]


# --- the pure mapper: event outbox -> decision-service ingest -------------------------------
# It performs NO fulfillment: it never derives an execution_request, and has no side effects.


def build_reservation_dispatch_ingest(
    *,
    event_type: str,
    source_event_id: str,
    payload: Mapping[str, Any] | None,
    correlation_id: str | None = None,
    causation_id: str | None = None,
) -> dict[str, Any]:
    """Map one delivered outbox event to the decision-service ingest body.

    ``source_event_id`` is the platform ``events.event_id`` — the sink's dedup anchor, so a
    redelivered event maps to the same request and is a no-op at the inbox. Raises ValueError on
    an unsupported event type or a missing event id (fail-closed: never silently drop a delivery).
    """
    if not isinstance(event_type, str) or event_type not in SUPPORTED_DISPATCH_EVENTS:
        raise ValueError(f"UNSUPPORTED_DISPATCH_EVENT:{event_type}")
    if not isinstance(source_event_id, str) or not source_event_id.strip():
        raise ValueError("MISSING_SOURCE_EVENT_ID")
    if payload is not None and not isinstance(payload, Mapping):
        raise ValueError("INVALID_DISPATCH_PAYLOAD")
    p: Mapping[str, Any] = payload if payload is not None else {}
    reservation_ids = p.get("reservation_ids")
    # Never turn strings into characters, or mappings into keys, in an owner identity list.
    if reservation_ids is not None and (
        not isinstance(reservation_ids, list)
        or any(not isinstance(item, str) or not item.strip() for item in reservation_ids)
    ):
        raise ValueError("INVALID_RESERVATION_IDS")
    return {
        "source_event_id": source_event_id,
        "event_type": event_type,
        "evaluation_id": p.get("evaluation_id"),
        "reservation_ids": list(reservation_ids) if reservation_ids is not None else [],
        "execution_ref_type": p.get("execution_ref_type"),
        "execution_ref_id": p.get("execution_ref_id"),
        "correlation_id": str(correlation_id) if correlation_id else None,
        "causation_id": str(causation_id) if causation_id else None,
        # The full delivered payload is preserved verbatim for provenance/audit at the sink.
        "raw_payload": dict(p),
    }


# --- the live relay -------------------------------------------------------------------------


def relay_enabled() -> bool:
    """Default-off: with the flag unset the relay never runs (events rest in the outbox)."""
    return os.getenv(RELAY_FLAG, "").strip().lower() in ("1", "true", "yes", "on")


def durable_for_subject(subject: str, base: str = DURABLE_BASE) -> str:
    """This subject's own durable name (full-subject suffix, so no two subjects collide)."""
    suffix = _DURABLE_UNSAFE.sub("-", subject.removeprefix(SUBJECT_PREFIX)).strip("-")
    if not suffix:
        raise ValueError(f"subject yields no durable suffix: {subject!r}")
    return f"{base}-{suffix}"


def settlement_for(result: dict[str, Any]) -> str:
    """Pure: map a handler outcome to the JetStream settlement — ``ack`` | ``nak`` | ``term``.

    Only a settled inbox POST (or a foreign event that is not ours to relay) is acked. A retryable
    failure is nak'ed so JetStream redelivers it instead of the intent vanishing.
    """
    outcome = result.get("outcome")
    if outcome == "delivered":
        return "ack"
    if outcome == "skipped":
        return "ack" if result.get("reason") == "unsupported_event" else "term"
    if outcome == "failed" and result.get("status") in _PERMANENT_STATUSES:
        return "term"
    return "nak"


def delivery_count(msg: Any) -> int:
    """JetStream's ``num_delivered`` for this message (1 when unknown)."""
    try:
        return max(int(msg.metadata.num_delivered), 1)
    except Exception:  # noqa: BLE001 — metadata absent or unparsable
        return 1


def redelivery_delay(num_delivered: int) -> float:
    """Exponential nak delay: 15 s, 30 s, 60 s … capped at NAK_MAX_DELAY_SECONDS."""
    exponent = min(max(num_delivered - 1, 0), 16)
    return min(NAK_DELAY_SECONDS * (2**exponent), NAK_MAX_DELAY_SECONDS)


def _settlement_reason(result: dict[str, Any]) -> str:
    parts = [str(result.get("outcome"))]
    for key in ("reason", "status", "error"):
        if result.get(key) is not None:
            parts.append(f"{key}={result[key]}")
    return ";".join(parts)


async def publish_dead_letter(js: Any, msg: Any, *, reason: str, num_delivered: int) -> bool:
    """Best-effort: publish the original envelope plus reason to DLQ_SUBJECT. Never raises."""
    if js is None:
        return False
    try:
        metadata = msg.metadata
        source_id = f"{metadata.stream}:{metadata.sequence.stream}"
    except Exception:  # noqa: BLE001 — core message or test double without metadata
        source_id = None
    try:
        data = msg.data
        body = {
            "dead_lettered_at": time.strftime("%Y-%m-%dT%H:%M:%SZ", time.gmtime()),
            "envelope": data.decode("utf-8", errors="replace")
            if isinstance(data, bytes | bytearray)
            else str(data),
            "num_delivered": num_delivered,
            "reason": reason[:500],
            "source_id": source_id,
            "source_subject": getattr(msg, "subject", None),
            "worker": WORKER_NAME,
        }
        headers = {"Nats-Msg-Id": f"{DLQ_SUBJECT}:{source_id}"} if source_id else None
        await js.publish(
            "sahool.dlq.irrigation_dispatch_relay",
            json.dumps(body, sort_keys=True).encode("utf-8"),
            headers=headers,
        )
        return True
    except Exception as exc:  # noqa: BLE001 — the caller keeps the message instead
        logger.warning("dispatch relay: dead-letter publish failed (%s): %s", reason, exc)
        return False


async def _settle(
    msg: Any, decision: str, *, js: Any = None, reason: str = "", dead_letter: bool = False
) -> str:
    """Apply the settlement when the message is a JetStream delivery (core messages have none).

    ``dead_letter`` marks a relay wired to JetStream (``js`` given): every ``term`` and the
    last bounded ``nak`` go to DLQ_SUBJECT first, and a failed publish keeps the message. A
    handler built without a sink (``js=None``) keeps the legacy ``term`` — a JetStream
    relay always passes one (``run_relay``).
    """
    if not hasattr(msg, "ack"):
        return "none"
    num_delivered = delivery_count(msg)
    if decision == "nak" and num_delivered >= MAX_DELIVERIES:
        decision = "term"
        reason = f"{reason};deliveries_exhausted:{num_delivered}"
    if decision == "ack":
        await msg.ack()
        return "ack"
    if decision == "term":
        if dead_letter and not await publish_dead_letter(
            js, msg, reason=reason, num_delivered=num_delivered
        ):
            await msg.nak(delay=redelivery_delay(num_delivered))
            return "nak"
        await msg.term()
        return "term"
    await msg.nak(delay=redelivery_delay(num_delivered))
    return "nak"


def consumer_config() -> Any:
    """Config for a durable this relay creates: bounded ``max_deliver`` (never unlimited)."""
    try:
        from nats.js.api import ConsumerConfig
    except ImportError:  # no client library (or a test double): nothing to create anyway
        return None
    return ConsumerConfig(max_deliver=CONSUMER_MAX_DELIVER)


def subscribed_subjects() -> tuple[str, ...]:
    override = os.getenv("RESERVATION_DISPATCH_RELAY_SUBJECTS", "").strip()
    if override:
        return tuple(s.strip() for s in override.split(",") if s.strip())
    return DEFAULT_SUBJECTS


async def handle_delivered_message(raw: bytes, *, post_fn: PostFn) -> dict[str, Any]:
    """The pure, infrastructure-free heart: decode a delivered NATS envelope, map it to the ingest
    body (fail-closed on an unsupported/id-less event — never silently drop), and POST it to the
    inbox. Returns a structured outcome; performs NO fulfillment."""
    try:
        envelope = json.loads(raw)
    except (ValueError, TypeError):
        logger.warning("dispatch relay: dropping malformed envelope")
        return {"outcome": "skipped", "reason": "malformed_json"}
    if not isinstance(envelope, dict):
        return {"outcome": "skipped", "reason": "malformed_json"}

    event_type = envelope.get("event_type")
    if not isinstance(event_type, str) or not event_type or event_type != event_type.strip():
        return {"outcome": "skipped", "reason": "invalid_event_type"}
    if event_type not in SUPPORTED_DISPATCH_EVENTS:
        # Not a reservation dispatch event — a wildcard subscription would see other traffic.
        return {"outcome": "skipped", "reason": "unsupported_event"}
    try:
        body = build_reservation_dispatch_ingest(
            event_type=event_type,
            source_event_id=envelope.get("event_id"),
            payload=envelope.get("payload"),
            correlation_id=envelope.get("correlation_id"),
            causation_id=envelope.get("causation_id"),
        )
    except ValueError as exc:
        logger.warning("dispatch relay: unmappable event: %s", exc)
        return {"outcome": "skipped", "reason": str(exc)}

    tenant_id = envelope.get("tenant_id")
    # The service-authenticated POST sends this identity verbatim in an HTTP header.
    # An immutable invalid identity belongs on the permanent/DLQ path.
    if (
        not isinstance(tenant_id, str)
        or not tenant_id
        or not tenant_id.isascii()
        or not tenant_id.isprintable()
        or tenant_id != tenant_id.strip()
    ):
        logger.warning("dispatch relay: invalid tenant identity in envelope")
        return {"outcome": "skipped", "reason": "invalid_tenant_id"}
    status, resp = await post_fn(tenant_id, body)
    if status in _SETTLED_STATUSES:
        expected_state = (
            "failure_notice"
            if event_type == "irrigation.reservation.dispatch_failed"
            else "received"
        )
        # HTTP success alone does not establish durable delivery. Bind the receipt to
        # this tenant and event before acknowledging JetStream; otherwise retry.
        if (
            isinstance(resp, dict)
            and all(resp.get(flag) is True for flag in ("accepted", "authoritative", "persisted"))
            and resp.get("tenant_id") == tenant_id
            and resp.get("dispatch_state") == expected_state
            and resp.get("status") in (expected_state, "duplicate")
            and resp.get("replay") is (resp.get("status") == "duplicate")
            and all(
                isinstance(resp.get(key), str) and resp[key].strip()
                for key in ("inbox_id", "receipt_id")
            )
            and all(
                key in resp and resp[key] == body[key]
                for key in (
                    "source_event_id",
                    "event_type",
                    "evaluation_id",
                    "execution_ref_type",
                    "execution_ref_id",
                )
            )
        ):
            return {
                "outcome": "delivered",
                "status": status,
                "source_event_id": body["source_event_id"],
            }
        logger.warning("dispatch relay: unverified inbox receipt for %s", body["source_event_id"])
        return {
            "outcome": "failed",
            "status": status,
            "source_event_id": body["source_event_id"],
            "reason": "inbox_receipt_unverified",
        }
    # Non-2xx (incl. 503 mirror / SoR-off): not settled — surfaced for the caller to retry/log. The
    # sink's dedup makes a later redelivery safe. Never fulfilled here.
    logger.warning(
        "dispatch relay: inbox POST not settled (status=%s) for %s",
        status,
        body["source_event_id"],
    )
    return {
        "outcome": "failed",
        "status": status,
        "source_event_id": body["source_event_id"],
        "detail": resp,
    }


async def _default_post(tenant_id: str | None, body: dict[str, Any]) -> tuple[int, Any]:
    """Return the transport status and decoded body; do not collapse it to a dict."""
    import httpx

    url = f"{decision_service_url()}/{INGEST_PATH.lstrip('/')}"
    try:
        async with httpx.AsyncClient(timeout=20.0) as client:
            response = await client.post(
                url,
                json=body,
                headers=decision_service_headers(tenant_id=tenant_id),
            )
    except httpx.HTTPError as exc:
        return 502, {"detail": f"decision-service unavailable: {type(exc).__name__}"}
    try:
        payload: Any = response.json()
    except ValueError:
        payload = response.text
    return response.status_code, payload


def make_message_handler(
    post: PostFn, heartbeat: HeartbeatState, *, js: Any = None
) -> Callable[[Any], Awaitable[None]]:
    """The NATS callback: relay one delivery and leave a heartbeat behind it.

    ``js`` is the JetStream context the dead letters go to (see ``_settle``).

    A handler error marks the beat ``failed`` (the probe reports it with the error text) but
    never kills the subscription — the next delivery may succeed and mark it running again.
    """

    async def _on_message(msg: Any) -> None:
        try:
            result = await handle_delivered_message(msg.data, post_fn=post)
        except Exception as exc:  # noqa: BLE001 — a single bad message must not kill the worker
            logger.warning("dispatch relay handler error: %s", exc)
            heartbeat.mark_error(f"{type(exc).__name__}: {exc}")
            result = {"outcome": "error", "error": type(exc).__name__}
        else:
            # The structured outcome IS the health signal — a handler that returns is not a
            # handler that delivered. Only `delivered` counts; a `failed` POST (503 mirror,
            # SoR-off, 502) is an error the probe must show; `skipped` proves liveness only.
            outcome = result.get("outcome")
            if outcome == "delivered":
                heartbeat.mark_poll(1)
            elif outcome == "failed":
                heartbeat.mark_error(
                    f"inbox_post_not_settled:status={result.get('status')} "
                    f"event={result.get('source_event_id')}"
                )
            else:
                _touch_alive(heartbeat)
        heartbeat.write()
        try:
            await _settle(
                msg,
                settlement_for(result),
                js=js,
                reason=_settlement_reason(result),
                dead_letter=js is not None,
            )
        except Exception as exc:  # noqa: BLE001 — unacked ⇒ JetStream redelivers after ack_wait
            logger.warning("dispatch relay settlement error: %s", exc)

    return _on_message


def _touch_alive(heartbeat: HeartbeatState) -> None:
    """Refresh `last_poll_at` without changing state or counters.

    Used for beats that prove the process is alive but say nothing about delivery: a skipped
    (foreign) message, or the idle tick. A `failed` state is deliberately preserved — only a
    `delivered` outcome clears it — so a relay whose last POST failed stays unhealthy until a
    delivery actually succeeds, instead of turning green sixty seconds later by the clock.
    """
    heartbeat.last_poll_at = time.time()
    if heartbeat.current_state == "starting":
        heartbeat.current_state = "running"


async def idle_with_heartbeat(heartbeat: HeartbeatState, *, state: str) -> None:
    """Wait forever, beating every IDLE_BEAT_SECONDS so the probe can tell 'waiting' from 'dead'.

    ``state`` is what the beat reports (``idle`` when the feature flag is off, ``running`` while
    subscribed) — a disabled relay is healthy *and* visibly idle, never disguised as working.
    A ``failed`` state set by a message handler is never overwritten here: the clock proves the
    process is alive, not that delivery recovered.
    """
    while True:
        if heartbeat.current_state == "failed":
            _touch_alive(heartbeat)
        else:
            heartbeat.mark_poll(0)
            heartbeat.current_state = state
        heartbeat.write()
        await asyncio.sleep(IDLE_BEAT_SECONDS)


async def run_relay(
    *, post_fn: PostFn | None = None, heartbeat: HeartbeatState | None = None
) -> None:
    """Connect NATS, subscribe to the reservation dispatch subjects, and relay each delivery to the
    inbox until cancelled. No-op (with a clear log) when the relay flag is off."""
    if not relay_enabled():
        logger.info("reservation dispatch relay disabled (%s unset) — not starting", RELAY_FLAG)
        return
    nats_url = os.getenv("NATS_URL") or os.getenv("SAHOOL_NATS_URL") or "nats://sahool-nats:4222"
    post = post_fn or _default_post
    beat = heartbeat or HeartbeatState(WORKER_NAME)

    import nats  # type: ignore
    from shared.broker_url import redact_broker_url

    # nats-py also applies unlimited reconnects to the first connection. Bound only
    # startup and let Compose restart a failed worker. Established links keep retrying.
    try:
        nc = await asyncio.wait_for(
            nats.connect(nats_url, max_reconnect_attempts=-1, inbox_prefix=INBOX_PREFIX),
            timeout=INITIAL_CONNECT_TIMEOUT_SECONDS,
        )
    except Exception as exc:
        # A broker exception may contain a credential-bearing URL.
        reason = f"NATS initial connection failed ({type(exc).__name__})"
        beat.mark_error(reason)
        beat.write()
        raise RuntimeError(reason) from None
    js = nc.jetstream()
    # `NATS_URL` صار يحمل الاعتماد — يُطبَع مُنقّى (NATS-BROKER-HAS-NO-AUTHENTICATION-…-01).
    logger.info("reservation dispatch relay connected to NATS at %s", redact_broker_url(nats_url))

    on_message = make_message_handler(post, beat, js=js)
    try:
        for subject in subscribed_subjects():
            durable = durable_for_subject(subject)
            await js.subscribe(
                subject,
                durable=durable,
                cb=on_message,
                manual_ack=True,
                config=consumer_config(),
            )
            logger.info("reservation dispatch relay bound %s as durable %s", subject, durable)
        await idle_with_heartbeat(beat, state="running")
    finally:
        await nc.drain()


def main() -> int:
    logging.basicConfig(level=os.getenv("LOG_LEVEL", "INFO"))

    async def _serve() -> None:
        heartbeat = HeartbeatState(WORKER_NAME)
        heartbeat.write()  # `starting` — a fresh file before NATS is even reachable
        if not relay_enabled():
            # Started (e.g. under the `relay` profile) but the feature is off: idle instead of
            # exiting, so the container stays a harmless no-op without restart-thrashing.
            logger.info("reservation dispatch relay disabled (%s unset) — idling", RELAY_FLAG)
            await idle_with_heartbeat(heartbeat, state="idle")
        await run_relay(heartbeat=heartbeat)

    asyncio.run(_serve())
    return 0


if __name__ == "__main__":
    raise SystemExit(main())
