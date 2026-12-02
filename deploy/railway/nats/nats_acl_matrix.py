"""Independent allowed/denied ACL matrix for the nine broker identities.

Written by hand from the reviewed contract in ``nats/nats.conf`` (not generated from it, so a bug in
a parser cannot hide a bug in the conf). ``tests_v9/test_railway_nats_adapter.py`` cross-checks it
against the conf: every ``allowed`` probe must be covered by that identity's allow list and every
``denied`` probe must not be. The acceptance job proves it live, before any stream exists.

Probe subjects are concrete. ``{R}`` is replaced with the run token. Subjects that would CHANGE
broker state if allowed and the stream existed (``STREAM.CREATE.sahool``) are deliberately not probed
as "allowed": the create-only apply stage proves that one. Nothing here is widened for tests.
"""

from __future__ import annotations

ADMIN_DENIED = (
    "$JS.API.STREAM.DELETE.sahool",
    "$JS.API.STREAM.PURGE.sahool",
    "$JS.API.STREAM.UPDATE.sahool",
    "$JS.API.CONSUMER.DELETE.sahool.notif_domain_events",
    "$SYS.REQ.SERVER.PING",
    "$JS.API.STREAM.CREATE.acl_probe_other",
    "$JS.API.STREAM.MSG.GET.sahool",  # no identity may read stored messages directly (not in nats.conf)
)
#: ">" and "sahool.>" are wildcard subscriptions no identity may hold (every allow list is _INBOX-scoped).
SUB_DENIED_COMMON = ("sahool.events.acl.{R}", "$JS.API.acl.{R}", "$SYS.acl.{R}", ">", "sahool.>")


def _inbox(identity: str) -> str:
    return f"_INBOX_{identity}"


def _other_inboxes(identity: str) -> tuple[str, ...]:
    others = [i for i in IDENTITIES if i != identity]
    return tuple(f"{_inbox(o)}.{{R}}" for o in others[:2])


#: identity -> env var holding its password (the nine mandatory variables).
PASSWORD_ENV = {
    "sahool-platform": "NATS_PLATFORM_PASSWORD",
    "sahool-phase-runtime-outbox-worker": "NATS_OUTBOX_WORKER_PASSWORD",
    "sahool-plugin-runtime-worker": "NATS_PLUGIN_WORKER_PASSWORD",
    "sahool-model-registry-worker": "NATS_MODEL_WORKER_PASSWORD",
    "sahool-actuator-dispatch-worker": "NATS_ACTUATOR_WORKER_PASSWORD",
    "sahool-reservation-dispatch-relay-worker": "NATS_RELAY_WORKER_PASSWORD",
    "sahool-canonical-execution-learning-worker": "NATS_LEARNING_WORKER_PASSWORD",
    "sahool-notification-agent": "NATS_NOTIFICATION_PASSWORD",
    "sahool-vegetation-analysis": "NATS_VEGETATION_PASSWORD",
}
IDENTITIES = tuple(PASSWORD_ENV)

_RELAY_FAILED = "reservation-dispatch-relay-v1-irrigation-reservation-dispatch_failed"
_LEARN_DONE = "canonical-execution-learning-v1-irrigation-execution-completed"

#: identity -> {"pub_allowed", "pub_denied", "sub_allowed", "sub_denied"}
MATRIX: dict[str, dict[str, tuple[str, ...]]] = {
    "sahool-platform": {
        "pub_allowed": (
            "sahool.events.acl.{R}",
            "$JS.API.STREAM.INFO.sahool",
            "$JS.API.CONSUMER.INFO.sahool.notif_domain_events",
            "$JS.API.CONSUMER.INFO.sahool.notif_domain_events_queue_v1",
        ),
        "pub_denied": (
            "sahool.tenant.t.satellite.f.computed",
            "sahool.dlq.irrigation_dispatch_relay",
            "$JS.API.STREAM.CREATE.sahool",
            "$JS.API.STREAM.NAMES",
            "$JS.API.INFO",
            "$JS.API.CONSUMER.INFO.sahool.notif_satellite",
            *ADMIN_DENIED,
        ),
        "sub_allowed": ("_INBOX_sahool-platform.{R}",),
        "sub_denied": ("_INBOX.{R}", *_other_inboxes("sahool-platform"), *SUB_DENIED_COMMON),
    },
    "sahool-phase-runtime-outbox-worker": {
        "pub_allowed": (
            "sahool.events.phase9.execution_plan.created",
            "sahool.events.phase9.autonomy_cycle.completed",
        ),
        "pub_denied": (
            "sahool.events.phase9.other",
            "sahool.events.field.updated",
            "sahool.tenant.t.satellite.f.computed",
            "$JS.API.STREAM.INFO.sahool",
            *ADMIN_DENIED,
        ),
        "sub_allowed": (),
        "sub_denied": (
            "_INBOX_sahool-phase-runtime-outbox-worker.{R}",
            "_INBOX.{R}",
            *SUB_DENIED_COMMON,
        ),
    },
    "sahool-plugin-runtime-worker": {
        "pub_allowed": (
            "sahool.plugin.execution.requested",
            "sahool.events.field.updated",
            "sahool.events.recommendation.before",
            "sahool.events.recommendation.after",
            "sahool.events.recommendation.created",
            "sahool.events.alert.created",
            "sahool.events.operation.completed",
            "sahool.events.model.promoted",
            "sahool.events.billing.usage.recorded",
            "sahool.events.digital_twin.snapshot.created",
        ),
        "pub_denied": (
            "sahool.events.acl.{R}",
            "sahool.model.promotion.requested",
            "$JS.API.STREAM.INFO.sahool",
            *ADMIN_DENIED,
        ),
        "sub_allowed": (),
        "sub_denied": ("_INBOX_sahool-plugin-runtime-worker.{R}", "_INBOX.{R}", *SUB_DENIED_COMMON),
    },
    "sahool-model-registry-worker": {
        "pub_allowed": ("sahool.model.promotion.requested", "sahool.model.rollback.requested"),
        "pub_denied": (
            "sahool.plugin.execution.requested",
            "sahool.events.acl.{R}",
            "$JS.API.STREAM.INFO.sahool",
            *ADMIN_DENIED,
        ),
        "sub_allowed": (),
        "sub_denied": ("_INBOX_sahool-model-registry-worker.{R}", "_INBOX.{R}", *SUB_DENIED_COMMON),
    },
    "sahool-actuator-dispatch-worker": {
        "pub_allowed": ("sahool.actuator.dispatch.requested",),
        "pub_denied": (
            "sahool.actuator.dispatch.executed",
            "sahool.plugin.execution.requested",
            "sahool.events.acl.{R}",
            "$JS.API.STREAM.INFO.sahool",
            *ADMIN_DENIED,
        ),
        "sub_allowed": (),
        "sub_denied": (
            "_INBOX_sahool-actuator-dispatch-worker.{R}",
            "_INBOX.{R}",
            *SUB_DENIED_COMMON,
        ),
    },
    "sahool-reservation-dispatch-relay-worker": {
        "pub_allowed": (
            "sahool.dlq.irrigation_dispatch_relay",
            "$JS.API.STREAM.NAMES",
            f"$JS.API.CONSUMER.INFO.sahool.{_RELAY_FAILED}",
            f"$JS.ACK.sahool.{_RELAY_FAILED}.acl.{{R}}",
        ),
        "pub_denied": (
            "sahool.dlq.canonical_execution_learning",
            "sahool.events.acl.{R}",
            "$JS.API.INFO",
            "$JS.API.STREAM.INFO.sahool",
            "$JS.API.CONSUMER.INFO.sahool.notif_domain_events",
            *ADMIN_DENIED,
        ),
        "sub_allowed": ("_INBOX_sahool-reservation-dispatch-relay-worker.{R}",),
        "sub_denied": (
            "_INBOX.{R}",
            *_other_inboxes("sahool-reservation-dispatch-relay-worker"),
            *SUB_DENIED_COMMON,
        ),
    },
    "sahool-canonical-execution-learning-worker": {
        "pub_allowed": (
            "sahool.dlq.canonical_execution_learning",
            "$JS.API.INFO",
            "$JS.API.STREAM.NAMES",
            f"$JS.API.CONSUMER.INFO.sahool.{_LEARN_DONE}",
            f"$JS.ACK.sahool.{_LEARN_DONE}.acl.{{R}}",
        ),
        "pub_denied": (
            "sahool.dlq.irrigation_dispatch_relay",
            "sahool.events.acl.{R}",
            "$JS.API.STREAM.INFO.sahool",
            "$JS.API.CONSUMER.INFO.sahool.notif_domain_events",
            *ADMIN_DENIED,
        ),
        "sub_allowed": ("_INBOX_sahool-canonical-execution-learning-worker.{R}",),
        "sub_denied": (
            "_INBOX.{R}",
            *_other_inboxes("sahool-canonical-execution-learning-worker"),
            *SUB_DENIED_COMMON,
        ),
    },
    # Documented exception: `_INBOX.>` (legacy durables' deliver subjects are stored in the stream).
    "sahool-notification-agent": {
        "pub_allowed": (
            "sahool.notification.dead_letter",
            "$JS.API.STREAM.INFO.sahool",
            "$JS.API.STREAM.NAMES",
            "$JS.API.CONSUMER.INFO.sahool.notif_domain_events",
            "$JS.API.CONSUMER.DURABLE.CREATE.sahool.notif_satellite",
            "$JS.ACK.sahool.notif_domain_events.acl.{R}",
        ),
        "pub_denied": (
            "sahool.events.acl.{R}",
            "sahool.tenant.t.satellite.f.computed",
            "$JS.API.INFO",
            "$JS.API.CONSUMER.DURABLE.CREATE.sahool.acl_unlisted",
            *ADMIN_DENIED,
        ),
        "sub_allowed": ("_INBOX.{R}",),
        "sub_denied": (
            "_INBOX_sahool-platform.{R}",
            "_INBOX_sahool-vegetation-analysis.{R}",
            *SUB_DENIED_COMMON,
        ),
    },
    "sahool-vegetation-analysis": {
        "pub_allowed": ("sahool.tenant.t1.satellite.f1.computed",),
        "pub_denied": (
            "sahool.tenant.t1.satellite.f1.other",
            "sahool.tenant.t1.weather.f1.computed",
            "sahool.events.acl.{R}",
            "$JS.API.STREAM.INFO.sahool",
            *ADMIN_DENIED,
        ),
        "sub_allowed": ("_INBOX_sahool-vegetation-analysis.{R}",),
        "sub_denied": (
            "_INBOX.{R}",
            *_other_inboxes("sahool-vegetation-analysis"),
            *SUB_DENIED_COMMON,
        ),
    },
}

assert tuple(MATRIX) == IDENTITIES
