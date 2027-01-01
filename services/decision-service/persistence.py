"""Decision-service persistence adapter for the planned System-of-Record migration.

Default runtime remains safe mirror mode. Persistence is enabled only when both:
- DECISION_SERVICE_SOR_ENABLED=true
- DATABASE_URL is set

This lets Sahool migrate with a strangler pattern: platform keeps authoritative writes until
real Postgres integration tests and backfill prove decision-service can be promoted.
"""

from __future__ import annotations

import asyncio
import functools
import hashlib
import json
import logging
import math
import os
import re
import uuid
import weakref
from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from decimal import Decimal
from fractions import Fraction
from typing import Any

from shared import automatic_irrigation_run as automatic_run
from shared import water_ledger_version as ledger_versions
from shared.agronomy.numeric_validation import validate_finite_result
from shared.ai.advice_farm_age import FARM_AGE_REFUSED
from shared.field_runtime_cohesion import derive_success, measure_outcome

logger = logging.getLogger(__name__)

# Snapshot identifiers (exploration bug: snapshot ids were stored without checks).
# A vegetation snapshot id this service stores is ``veg_`` + a bounded token; the server mints
# ``veg_`` + 20 hex, a producer may name its own within the same shape. A snapshot REFERENCE to
# evidence held by another service (weather, resources, outcome evidence) cannot be resolved
# here, so it is held to a format: printable, no whitespace or control characters, bounded.
VEGETATION_SNAPSHOT_ID_RE = re.compile(r"^veg_[A-Za-z0-9_-]{8,64}$")
SNAPSHOT_REFERENCE_RE = re.compile(r"^[A-Za-z0-9][A-Za-z0-9._:/=+-]{0,199}$")


def snapshot_reference_format_error(value: Any) -> str | None:
    """``invalid_snapshot_id`` when ``value`` is not a well-formed snapshot reference."""
    if not isinstance(value, str) or not SNAPSHOT_REFERENCE_RE.fullmatch(value):
        return "invalid_snapshot_id"
    if value.startswith("veg_") and not VEGETATION_SNAPSHOT_ID_RE.fullmatch(value):
        return "invalid_snapshot_id"
    return None


class SnapshotIdConflict(Exception):
    """A client-named snapshot id is already taken (by other evidence, or another tenant)."""


_TRUTHY = {"1", "true", "yes", "on"}


def sor_enabled() -> bool:
    return os.getenv("DECISION_SERVICE_SOR_ENABLED", "").strip().lower() in _TRUTHY and bool(
        os.getenv("DATABASE_URL", "").strip()
    )


# W4-05 (owner decision 2026-11-16): the WX-12 model-lifecycle loop is stopped until a real owner
# exists for its four external backends (traffic controller, inference verifier, metrics source,
# training backend; services/model-registry-adapter/runtime.py). OFF by default. While off, the
# WX-12 write endpoints refuse before any write and the runtime-work feed omits the WX-12 work
# types in its query, so their rows stay pending, untouched, and resume when the flag is on.
MODEL_LIFECYCLE_WORK_TYPES = (
    "post_activation_verification",
    "rollout_apply",
    "retraining_dispatch",
    "monitoring_window",
    "active_state_reconcile",
)


def model_lifecycle_enabled() -> bool:
    return os.getenv("DECISION_MODEL_LIFECYCLE_ENABLED", "").strip().lower() in _TRUTHY


def sor_requested_without_db() -> bool:
    return os.getenv("DECISION_SERVICE_SOR_ENABLED", "").strip().lower() in _TRUTHY and not bool(
        os.getenv("DATABASE_URL", "").strip()
    )


def database_url() -> str:
    return os.getenv("DATABASE_URL", "").strip()


def now_iso() -> str:
    return datetime.now(UTC).isoformat()


_FALSY = {"0", "false", "no", "off"}


def _production_environment() -> bool:
    """The service's production detection: SAHOOL_ENV (``main._is_production``) or ENVIRONMENT
    (``main.agronomic_context_required``) naming production; either one arms production rules."""
    return any(
        os.getenv(name, "").strip().lower() in {"production", "prod"}
        for name in ("SAHOOL_ENV", "ENVIRONMENT")
    )


def separation_of_duties_required() -> bool:
    """DECISION_REQUIRE_SEPARATION_OF_DUTIES: an explicit value wins; unset, it is ON in
    production and OFF elsewhere. When on, the actor of a governance step may not be the actor of
    the step it checks. Model activation and bound dispatch always require separate actors."""
    explicit = os.getenv("DECISION_REQUIRE_SEPARATION_OF_DUTIES", "").strip().lower()
    if explicit in _TRUTHY:
        return True
    if explicit in _FALSY:
        return False
    return _production_environment()


def same_actor(first: Any, second: Any) -> bool:
    """True when both identities are present and name the same actor (trimmed, case-folded).
    An absent identity is never "the same": there is nothing to compare.

    F180-N04 (ADR-0052): one definition for every approval path, in
    ``shared.security.specialty_authority``; this name stays for the callers and tests here."""
    from shared.security.specialty_authority import same_actor as _shared_same_actor

    return _shared_same_actor(first, second)


def separation_of_duties_violation(first: Any, second: Any) -> bool:
    return separation_of_duties_required() and same_actor(first, second)


# --- Single-operator self-approval exception (DECISION-SOD-SINGLE-USER-FARM-POLICY-01) -----
# Owner decision 2026-11-09: a farm with one user may explicitly self-approve a LOW-risk
# candidate under an audited, tenant-scoped exception; anything higher still needs an
# independent approver. It covers ONLY the creator/reviewer check of ``review_decision``: the
# reviewer/authorizer check (dispatch authorization, the step toward physical effect) and the
# model-activation requester/approver check are never relaxed. Default OFF: with nothing
# configured, behaviour is exactly the strict separation of duties.
SELF_APPROVAL_POLICY_ID = "decision-sod-single-operator-exception"
SELF_APPROVAL_POLICY_VERSION = "1"
SELF_APPROVAL_TENANTS_ENV = "DECISION_SOD_SELF_APPROVAL_TENANTS"
SELF_APPROVAL_DECISION_TYPES_ENV = "DECISION_SOD_SELF_APPROVAL_DECISION_TYPES"
SELF_APPROVAL_MAX_RISK_ENV = "DECISION_SOD_SELF_APPROVAL_MAX_RISK"
# The persisted review reason of a self-approval: this prefix + canonical JSON. ``reason`` is
# part of the review's request_hash, so the audit marker cannot be stripped silently.
SELF_APPROVAL_REASON_PREFIX = "sod-self-approval-exception/v1:"
# Same vocabulary and the same fail-closed rule as the platform's decision dispatch
# (core/decision_dispatch.py): an undeclared or unknown risk level counts as CRITICAL.
RISK_ORDER = {"LOW": 0, "MEDIUM": 1, "HIGH": 2, "CRITICAL": 3}
# The configurable bound may never reach HIGH: HIGH/CRITICAL always need another person.
_SELF_APPROVAL_BOUND_CHOICES = ("LOW", "MEDIUM")
# Hard exclusions, whatever the configuration says. A decision type containing any of these
# fragments is physical-effect/actuation, financial or otherwise sensitive; listing one in the
# allowlist invalidates the whole configuration (so the exclusion is visible at config time).
SELF_APPROVAL_EXCLUDED_TYPE_FRAGMENTS = (
    # physical effect / actuation (irrigation, irrigation_deficit, irrigation_mpc, ...)
    "irrigation",
    "fertigation",
    "actuat",
    "dispatch",
    "command",
    "execution",
    "operation",
    "valve",
    "pump",
    "spray",
    "chemical",
    # financial
    "financ",
    "payment",
    "invoice",
    "billing",
    "credit",
    "loan",
    "purchase",
    "procure",
    "price",
    "market",
    "insurance",
    "subsid",
    "payout",
    # sensitive governance
    "activation",
    "promotion",
    "model",
    "access",
    "permission",
    "role",
    "credential",
    "tenant",
    "delete",
    "purge",
)
# Evidence keys that mean the candidate itself carries a physical-effect specification.
SELF_APPROVAL_EXCLUDED_VALUE_KEYS = (
    "manual_execution_source",
    automatic_run.SOURCE_KEY,
    "command",
    "command_payload",
    "actuator_command",
)
_DECISION_TYPE_RE = re.compile(r"^[a-z0-9_]{1,60}$")


def _normalize_tenant(value: Any) -> str | None:
    try:
        return str(uuid.UUID(str(value).strip()))
    except (ValueError, AttributeError, TypeError):
        return None


def decision_type_hard_excluded(decision_type: Any) -> bool:
    text = str(decision_type or "").strip().casefold()
    return not text or any(fragment in text for fragment in SELF_APPROVAL_EXCLUDED_TYPE_FRAGMENTS)


@functools.lru_cache(maxsize=8)
def parse_self_approval_policy(
    tenants_raw: str, types_raw: str, max_risk_raw: str
) -> dict[str, Any]:
    """Strict parse of the three settings. Returns ``{"enabled": False, "reason": ...}`` when
    unconfigured or malformed (logged once per distinct configuration), otherwise the policy.

    Malformed config disables the exception instead of stopping the service: the exception only
    relaxes a control, so failing closed means the strict separation of duties stays in force
    and the service stays available; the refusal code tells the caller the policy is invalid."""
    if not tenants_raw.strip():
        return {"enabled": False, "reason": "not_configured"}
    problems: list[str] = []
    tenants: set[str] = set()
    for item in tenants_raw.split(","):
        normalized = _normalize_tenant(item)
        if normalized is None:
            problems.append(f"{SELF_APPROVAL_TENANTS_ENV}: {item.strip()!r} is not a tenant UUID")
        else:
            tenants.add(normalized)
    types: set[str] = set()
    for item in types_raw.split(","):
        name = item.strip()
        if not _DECISION_TYPE_RE.fullmatch(name):
            problems.append(f"{SELF_APPROVAL_DECISION_TYPES_ENV}: {name!r} is not a decision type")
        elif decision_type_hard_excluded(name):
            problems.append(f"{SELF_APPROVAL_DECISION_TYPES_ENV}: {name!r} is hard-excluded")
        else:
            types.add(name)
    max_risk = (max_risk_raw or "LOW").strip().upper()
    if max_risk not in _SELF_APPROVAL_BOUND_CHOICES:
        problems.append(
            f"{SELF_APPROVAL_MAX_RISK_ENV}: {max_risk_raw!r} must be one of "
            f"{', '.join(_SELF_APPROVAL_BOUND_CHOICES)}"
        )
    if problems:
        logger.error(
            "self-approval exception DISABLED (strict separation of duties applies): %s",
            "; ".join(problems),
        )
        return {"enabled": False, "reason": "invalid", "problems": problems}
    return {
        "enabled": True,
        "tenants": frozenset(tenants),
        "decision_types": frozenset(types),
        "max_risk_level": max_risk,
    }


def self_approval_policy() -> dict[str, Any]:
    return parse_self_approval_policy(
        os.getenv(SELF_APPROVAL_TENANTS_ENV, ""),
        os.getenv(SELF_APPROVAL_DECISION_TYPES_ENV, ""),
        os.getenv(SELF_APPROVAL_MAX_RISK_ENV, ""),
    )


def candidate_risk_level(decision_value: Any) -> str:
    """The risk the candidate's producer declared (``decision_value.risk_level``), escalated to
    at least HIGH when the candidate requires an expert. Undeclared/unknown ⇒ CRITICAL."""
    value = decision_value if isinstance(decision_value, dict) else {}
    declared = str(value.get("risk_level") or "").strip().upper()
    level = declared if declared in RISK_ORDER else "CRITICAL"
    if value.get("requires_expert_review") is True and RISK_ORDER[level] < RISK_ORDER["HIGH"]:
        level = "HIGH"
    return level


_INDEPENDENT_APPROVER = (
    "an independent approver (a different user from the proposer) must review it"
)
_SELF_APPROVAL_REFUSALS = {
    "self_approval_policy_invalid": "the self-approval exception is misconfigured",
    "self_approval_not_enabled_for_tenant": "self-approval is not enabled for this tenant",
    "self_approval_covers_approval_only": "the self-approval exception covers approvals only",
    "self_approval_excluded_operation": (
        "physical-effect, financial and sensitive decisions are never self-approvable"
    ),
    "self_approval_operation_not_allowlisted": "this decision type is not allowlisted",
    "self_approval_risk_above_bound": "the decision's risk is above the self-approval bound",
    "self_approval_acknowledgement_required": (
        "self-approval requires self_approval_acknowledged=true and a self_approval_reason"
    ),
}


def evaluate_self_approval(
    *,
    tenant_id: str,
    action: str,
    decision_type: Any,
    decision_value: Any,
    proposer: Any,
    approver: str,
    acknowledged: bool,
    acknowledgement_reason: str | None,
    policy: dict[str, Any] | None = None,
) -> dict[str, Any]:
    """Pure verdict for a review whose reviewer IS the candidate's creator under separation of
    duties. ``{"allowed": True, "audit": {...}}`` or ``{"allowed": False, "refusal": code,
    "message": ...}`` — the refusal keeps the established ``separation_of_duties_violation``."""
    policy = self_approval_policy() if policy is None else policy
    value = decision_value if isinstance(decision_value, dict) else {}
    risk = candidate_risk_level(value)
    tenant = _normalize_tenant(tenant_id)
    ack_reason = (acknowledgement_reason or "").strip()
    if not policy.get("enabled"):
        code = (
            "self_approval_policy_invalid"
            if policy.get("reason") == "invalid"
            else "self_approval_not_enabled_for_tenant"
        )
    elif tenant is None or tenant not in policy["tenants"]:
        code = "self_approval_not_enabled_for_tenant"
    elif action != "approve":
        code = "self_approval_covers_approval_only"
    elif decision_type_hard_excluded(decision_type) or any(
        value.get(key) for key in SELF_APPROVAL_EXCLUDED_VALUE_KEYS
    ):
        code = "self_approval_excluded_operation"
    elif str(decision_type).strip() not in policy["decision_types"]:
        code = "self_approval_operation_not_allowlisted"
    elif RISK_ORDER[risk] > RISK_ORDER[policy["max_risk_level"]]:
        code = "self_approval_risk_above_bound"
    elif acknowledged is not True or not ack_reason:
        code = "self_approval_acknowledgement_required"
    else:
        return {
            "allowed": True,
            "audit": {
                "policy_id": SELF_APPROVAL_POLICY_ID,
                "policy_version": SELF_APPROVAL_POLICY_VERSION,
                "tenant_id": tenant,
                "decision_type": str(decision_type).strip(),
                "risk_level": risk,
                "max_risk_level": policy["max_risk_level"],
                "proposer": str(proposer).strip(),
                "approver": approver.strip(),
                "acknowledged": True,
                "reason": ack_reason,
            },
        }
    return {
        "allowed": False,
        "refusal": code,
        "message": (
            f"separation_of_duties_violation ({code}): {_SELF_APPROVAL_REFUSALS[code]}; "
            f"{_INDEPENDENT_APPROVER}"
        ),
    }


def self_approval_review_reason(audit: dict[str, Any], review_reason: str | None) -> str:
    """The persisted review reason of an exception self-approval (canonical, hash-bound)."""
    body = json.dumps(
        {"self_approval_exception": audit, "review_reason": review_reason or ""},
        sort_keys=True,
        separators=(",", ":"),
    )
    return SELF_APPROVAL_REASON_PREFIX + body


def self_approval_audit_from_reason(reason: Any) -> dict[str, Any] | None:
    """The audit marker inside a saved review reason, or None for an ordinary review."""
    if not isinstance(reason, str) or not reason.startswith(SELF_APPROVAL_REASON_PREFIX):
        return None
    try:
        body = json.loads(reason[len(SELF_APPROVAL_REASON_PREFIX) :])
    except ValueError:
        return None
    audit = body.get("self_approval_exception") if isinstance(body, dict) else None
    return audit if isinstance(audit, dict) else None


_POOLS: dict[int, Any] = {}
# One owner per loop: concurrent cold callers share one creation instead of each opening a
# pool and leaking all but the last. Weak keys so a dead loop's lock never reaches a new one.
_POOL_LOCKS: weakref.WeakKeyDictionary[asyncio.AbstractEventLoop, asyncio.Lock] = (
    weakref.WeakKeyDictionary()
)
_POOL_CLOSE_TIMEOUT_SECONDS = 5.0


class _PooledConnection:
    def __init__(self, pool: Any, conn: Any) -> None:
        self._pool = pool
        self._conn = conn

    def __getattr__(self, name: str) -> Any:
        return getattr(self._conn, name)

    async def close(self) -> None:
        if self._conn is not None:
            conn, self._conn = self._conn, None
            await self._pool.release(conn)


async def acquire_connection():
    try:
        import asyncpg  # type: ignore
    except ImportError as exc:  # pragma: no cover
        raise RuntimeError("asyncpg is required when DECISION_SERVICE_SOR_ENABLED=true") from exc
    loop = asyncio.get_running_loop()
    loop_id = id(loop)
    pool = _POOLS.get(loop_id)
    if pool is None:
        lock = _POOL_LOCKS.setdefault(loop, asyncio.Lock())
        async with lock:
            pool = _POOLS.get(loop_id)
            if pool is None:
                pool = await asyncpg.create_pool(
                    database_url(),
                    min_size=1,
                    max_size=int(os.getenv("DECISION_DB_POOL_MAX", "10")),
                    statement_cache_size=0,
                )
                _POOLS[loop_id] = pool
    return _PooledConnection(pool, await pool.acquire())


async def close_pools() -> None:
    """Close this loop's pool at shutdown within a bound; a restart then creates a fresh one."""
    loop = asyncio.get_running_loop()
    lock = _POOL_LOCKS.setdefault(loop, asyncio.Lock())
    async with lock:  # wait out an in-flight creation so its pool is closed here, not leaked
        pool = _POOLS.pop(id(loop), None)
    if pool is None:
        return
    try:
        await asyncio.wait_for(pool.close(), timeout=_POOL_CLOSE_TIMEOUT_SECONDS)
    except asyncio.CancelledError:
        pool.terminate()
        raise
    except Exception as exc:  # timeout or close failure: never leave backends open
        logger.warning("Decision pool close failed (%s); terminating", type(exc).__name__)
        pool.terminate()


async def _connect():
    return await acquire_connection()


def _json(value: Any) -> str:
    return json.dumps(value or {}, ensure_ascii=False, default=str)


async def _lookup_content_digest(conn: Any, *, tenant_id: str, decision_id: str) -> str | None:
    """v167: propagate the collision-free full digest down the chain from its authoritative
    source (decision_record). Downstream links (dispatch/outcome/recommendation) never trust a
    client-supplied digest — they read it server-side from the head row within the same
    tenant-bound transaction. Returns None when the head row is absent or carries no digest,
    keeping the column NULL-able and backward-compatible (never fails the write)."""
    if not decision_id:
        return None
    row = await conn.fetchrow(
        "SELECT content_digest FROM decision_record WHERE tenant_id=$1::uuid AND decision_id=$2",
        tenant_id,
        decision_id,
    )
    return row["content_digest"] if row else None


def decision_value_digest(decision_value: Any) -> str:
    """IRRIGATION-APPROVAL-NOT-BOUND-TO-DECISION-VERSION-01 — sha256 over canonical JSON of the
    evidence, computed HERE and never accepted from the client. Approval binds to it, a plan
    records it, and the platform re-checks it at the moment of manual execution (035)."""
    blob = json.dumps(
        decision_value or {}, sort_keys=True, separators=(",", ":"), ensure_ascii=False, default=str
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def decision_replay_mismatch(existing: Any, payload: Any) -> str | None:
    """Compare a stored decision_record row with a replayed write under the same decision_id.

    Returns None for a true replay, else the conflict reason. The version is compared by the
    server digest (035); a legacy row without one is compared by the digest of its stored
    evidence, so it is never treated as matching by default."""
    stored_digest = existing["decision_value_digest"]
    if not stored_digest:
        stored_value = existing["decision_value"]
        if isinstance(stored_value, str):
            stored_value = json.loads(stored_value)
        stored_digest = decision_value_digest(stored_value)
    if stored_digest != decision_value_digest(payload.decision_value):
        return "decision_id_payload_mismatch"
    for column in ("field_id", "decision_type", "stage"):
        if (existing[column] or None) != (getattr(payload, column, None) or None):
            return "decision_id_payload_mismatch"
    return None


def signed_advice_identity(*, tenant_id: str, payload: Any, carrier_key: str) -> str | None:
    """Identity committed to by the verified advice body, never its transport headers.

    Call only after check_decision_receipt. Explicit decision and candidate lineage IDs are
    already sealed, so retain their public contract. Otherwise derive from the signed evidence
    itself: changing an unsigned Idempotency-Key or retrying a dispatch cannot mint another row.
    Unsigned compatibility writes retain the old identity policy.
    """
    from shared.ai.advice_audit_receipt import BODY_DIGEST, RECEIPT_KEY, canonical_tenant

    if not os.getenv("ADVICE_RECEIPT_VERIFY_PUBLIC_KEY"):
        return None
    carrier = getattr(payload, carrier_key) or {}
    stamp = carrier.get(RECEIPT_KEY) if isinstance(carrier, Mapping) else None
    if not isinstance(stamp, Mapping) or BODY_DIGEST not in stamp:
        return None
    tenant = canonical_tenant(tenant_id)
    if carrier_key == "decision_value":
        if explicit := getattr(payload, "decision_id", None):
            return explicit
        lineage = carrier.get("candidate_lineage_id")
        if (
            getattr(payload, "stage", None) == "candidate"
            and isinstance(lineage, str)
            and lineage.strip()
        ):
            material = f"{tenant}:candidate:{lineage.strip()}"
            return "dec_" + hashlib.sha256(material.encode()).hexdigest()[:24]
    identity = json.dumps([tenant, carrier_key, stamp["event_id"], stamp[BODY_DIGEST]])
    prefix = "dec_" if carrier_key == "decision_value" else "disp_"
    return prefix + hashlib.sha256(identity.encode()).hexdigest()[:32]


def _require_persisted_advice_receipt(
    carrier_key: str, *, tenant_id: str, payload: Any, decision_id: str
) -> bool:
    """Apply ADR-0055 before a direct persistence call can touch the database."""
    from shared.ai.advice_audit_receipt import (
        UNVERIFIED,
        AdviceReceiptRefused,
        check_decision_receipt,
    )

    check_decision_receipt(payload, carrier_key, tenant_id=tenant_id)
    canonical_id = signed_advice_identity(
        tenant_id=tenant_id, payload=payload, carrier_key=carrier_key
    )
    if canonical_id is not None and canonical_id != decision_id:
        raise AdviceReceiptRefused(UNVERIFIED, "receipt_decision_id_mismatch")
    return canonical_id is not None


def _operations_done(
    plan_operation: Any, target_type: Any, layers: list[dict[str, Any]] | None
) -> list[dict[str, Any]]:
    """What a plan or a command does, as the policies on the age of advice name it."""
    from shared.actuation_killswitch import is_safe_direction, told_commands

    done = []
    if plan_operation is not None and not is_safe_direction(plan_operation):
        # A plan that names nothing is not a general one: the shortest age holds.
        operation = normalize_operation_type(plan_operation) or "unnamed"
        if operation in (MANUAL_IRRIGATION_OPERATION, automatic_run.OPERATION):
            operation = "irrigation"  # the platform's own names, which the policy does not list
        done.append({"operation_type": operation})
    told_to_open = layers is not None and _tells_to_open(target_type, layers)
    if told_to_open:
        done.append({"operation_type": "irrigation"})
    if layers and (told_to_open or _opens_water(layers)):
        # An irrigation that says fertigation, under a command key at any depth or as the type on
        # either layer, is held to the age of the soil as well.
        named = _layer_values(layers, ("operation_type", "action_type"))
        named += told_commands(layers[0])
        done += [
            {"operation_type": name}
            for name in named
            if normalize_operation_type(name).startswith("fertigation")
        ]
    return done


def _stored_advice_refusal(
    advice_source: Any,
    *,
    tenant_id: str,
    plan_operation: Any = None,
    target_type: str | None = None,
    layers: list[dict[str, Any]] | None = None,
) -> dict[str, Any] | None:
    """Why the decision as it is stored may not take its next step, or ``None`` (ADR-0055).

    The receipt was checked when the record arrived. Since then its age limit may have passed or
    a key been withdrawn, and a decision older than the check was never looked at. ``advice_source``
    is ``to_jsonb`` of the ``decision_record`` row read in the caller's own transaction. The body
    seal is not computed again: a trigger keeps the row's evidence as it arrived, and PostgreSQL
    may write a number in another way than the platform did.

    What is being done counts too: a general decision may carry an irrigation plan, and its advice
    is then held to the age of irrigation. So does a command that opens water, whatever its plan
    is called. A plan to stop is not held to a shorter age than its decision.

    A verifier without its keys raises (503), so that nobody takes it for a verdict.
    """
    from shared.ai.advice_audit_receipt import (
        BODY_DIGEST,
        RECEIPT_KEY,
        UNVERIFIED,
        AdviceReceiptRefused,
        check_advice_age,
        check_stamped_receipt,
    )

    record = _jsonish(advice_source)
    done = _operations_done(plan_operation, target_type, layers)
    try:
        citation = check_stamped_receipt(
            record["decision_value"],
            tenant_id=tenant_id,
            field_id=record["field_id"],
            beside={key: value for key, value in record.items() if key != "decision_value"},
        )
        if citation.cited and os.getenv("ADVICE_RECEIPT_VERIFY_PUBLIC_KEY"):
            # A signed stamp that names no body was never a stored record's own.
            seal = record["decision_value"][RECEIPT_KEY].get(BODY_DIGEST)
            if not isinstance(seal, str) or not re.fullmatch(r"[a-f0-9]{64}", seal):
                raise AdviceReceiptRefused(UNVERIFIED, "receipt_body_seal_missing_or_invalid")
        for operation in done if citation.cited else ():
            check_advice_age(record["decision_value"][RECEIPT_KEY], operation)
    except AdviceReceiptRefused as exc:
        if exc.status_code >= 500:
            raise
        return {"status": "conflict", "reason": exc.reason}
    return None


def _advice_field_question(
    advice_source: Any,
    *,
    plan_operation: Any,
    vouched: str | None,
    target_type: Any = None,
    layers: list[dict[str, Any]] | None = None,
    plan_zones: Any = None,
) -> dict[str, Any] | None:
    """What the platform must answer before a decision that cites advice is carried out: is the
    field still the one the advice was about? This service does not see the field. ``vouched`` is
    the receipt whose field the platform has just found unchanged. Call it after
    ``_stored_advice_refusal``, which proved the stamp. A plan to stop is asked nothing: water is
    stopped in the field as it is now."""
    from shared.actuation_killswitch import is_safe_direction, tells_a_person_only_to_stop
    from shared.ai.advice_audit_receipt import FIELD_UNCHECKED, RECEIPT_KEY
    from shared.ai.advice_farm_age import OPERATIONS_KEY, named_operations

    if is_safe_direction(plan_operation):
        return None
    record = _jsonish(advice_source)
    value = record["decision_value"]
    stamp = value.get(RECEIPT_KEY) if isinstance(value, dict) else None
    if stamp is None or record["field_id"] is None or vouched == stamp["event_id"]:
        return None
    # The farm may have set how old advice may be for this work (ADR-0064). Nothing is named for a
    # person who is sent to stop, whatever the plan is called: no setting holds a stop.
    operations = []
    if not tells_a_person_only_to_stop(target_type, layers or [], _jsonish(plan_zones)):
        beside = {k: v for k, v in record.items() if k != "decision_value"}
        operations = [
            *_operations_done(plan_operation, target_type, layers),
            *named_operations(value, beside),
        ]
    return {
        "status": "conflict",
        "reason": FIELD_UNCHECKED,
        "question": {
            "receipt_id": stamp["event_id"],
            "field_id": record["field_id"],
            OPERATIONS_KEY: operations,
        },
    }


def _plan_advice_check(advice_source: Any, *, tenant_id: str, plan_operation: Any) -> dict:
    """What a manual run needs to know of the advice behind its plan: why this service refuses it,
    or what the platform has to look at. A manual run asks for no execution request, so nothing else
    would tell. Reading a plan never fails for it: a check that cannot be made is a refusal here,
    and a run that is over is recorded whatever it says. A plan to stop is asked nothing."""
    from shared.actuation_killswitch import is_safe_direction
    from shared.ai.advice_audit_receipt import CHECK_UNAVAILABLE, AdviceReceiptRefused

    if is_safe_direction(plan_operation):
        return {"refusal": None, "question": None}
    try:
        refused = _stored_advice_refusal(
            advice_source, tenant_id=tenant_id, plan_operation=plan_operation
        )
    except AdviceReceiptRefused:  # a verifier without its keys
        refused = {"reason": CHECK_UNAVAILABLE}
    if refused:
        return {"refusal": refused["reason"], "question": None}
    asked = _advice_field_question(advice_source, plan_operation=plan_operation, vouched=None)
    return {"refusal": None, "question": asked and asked["question"]}


async def persist_decision_record(
    *, tenant_id: str, payload: Any, decision_id: str
) -> dict[str, Any]:
    _require_persisted_advice_receipt(
        "decision_value", tenant_id=tenant_id, payload=payload, decision_id=decision_id
    )
    # WX-10.7: a candidate carries operational review state in dedicated columns (not jsonb).
    is_candidate = payload.stage == "candidate"
    review_state = "pending_approval" if is_candidate else None
    candidate_lineage_id = (
        (payload.decision_value or {}).get("candidate_lineage_id") if is_candidate else None
    )
    # v167: promote the collision-free full digest (sha256, 64-hex) to a first-class,
    # indexed column so live lineage tracing queries the digest directly instead of the
    # 16-hex candidate_lineage_id (higher collision) or a decision_value JSONB scan. Extracted
    # from the same evidence the bridge writes; NULL for sources that carry no digest.
    content_digest = (payload.decision_value or {}).get("content_digest")
    # AC-1: optional-but-validated context lineage. When the three context IDs are supplied they
    # must exist for this tenant and match the field; when supplied the row is bound as 'ac-1'.
    ctx_ids = (
        getattr(payload, "agronomic_context_snapshot_id", None),
        getattr(payload, "field_historical_context_snapshot_id", None),
        getattr(payload, "feature_manifest_id", None),
    )
    has_context = all(ctx_ids)
    if any(ctx_ids) and not has_context:
        return {"status": "rejected", "reason": "partial_context_binding"}
    # AC-6: direct agronomic lineage — optional identity columns plus an optional immutable
    # vegetation-evidence reference and a client-claimed feature-manifest hash, all validated.
    vegetation_snapshot_id = getattr(payload, "vegetation_snapshot_id", None)
    feature_manifest_hash = getattr(payload, "feature_manifest_hash", None)
    season_id = getattr(payload, "season_id", None)
    embedded_season = (payload.decision_value or {}).get("season_id")
    if season_id is not None and embedded_season is not None and season_id != embedded_season:
        return {"status": "rejected", "reason": "decision_season_mismatch"}
    if automatic_problem := automatic_candidate_refusal(payload, tenant_id):
        return {"status": "rejected", "reason": automatic_problem}
    conn = await _connect()
    import asyncpg  # lazy like _connect(): only reachable when SoR/asyncpg is available

    try:
        async with conn.transaction():
            # Bind the tenant before touching RLS-protected authoritative tables.
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            if has_context:
                reason = await _validate_decision_context(
                    conn, tenant_id=tenant_id, field_id=payload.field_id, payload=payload
                )
                if reason:
                    return {"status": "rejected", "reason": reason}
            if vegetation_snapshot_id:
                reason = await _validate_vegetation_reference(
                    conn,
                    tenant_id=tenant_id,
                    field_id=payload.field_id,
                    season_id=season_id,
                    snapshot_id=vegetation_snapshot_id,
                    manifest_id=ctx_ids[2],
                    require_executable=payload.decision_type == "irrigation",
                )
                if reason:
                    return {"status": "rejected", "reason": reason}
            try:
                inserted = await conn.fetchval(
                    """
                    INSERT INTO decision_record
                      (decision_id, tenant_id, field_id, decision_type, region, stage,
                       decision_value, confidence, created_by, review_state, candidate_lineage_id,
                       agronomic_context_snapshot_id, field_historical_context_snapshot_id,
                       feature_manifest_id, context_contract_version,
                       season_id, crop_id, cultivar_id, vegetation_snapshot_id, feature_manifest_hash,
                       decision_value_digest, content_digest)
                    VALUES ($1, $2::uuid, $3, $4, $5, $6, $7::jsonb, $8, $9, $10, $11,
                            $12, $13, $14, $15, $16, $17, $18, $19, $20, $21, $22)
                    ON CONFLICT (decision_id) DO NOTHING
                    RETURNING decision_id
                    """,
                    decision_id,
                    tenant_id,
                    payload.field_id,
                    payload.decision_type,
                    payload.region,
                    payload.stage,
                    _json(payload.decision_value),
                    payload.confidence,
                    payload.created_by,
                    review_state,
                    candidate_lineage_id,
                    ctx_ids[0],
                    ctx_ids[1],
                    ctx_ids[2],
                    "ac-1" if has_context else "legacy_unbound",
                    season_id,
                    getattr(payload, "crop_id", None),
                    getattr(payload, "cultivar_id", None),
                    vegetation_snapshot_id,
                    feature_manifest_hash,
                    decision_value_digest(payload.decision_value),
                    content_digest,
                )
            except (
                asyncpg.exceptions.RaiseError,
                asyncpg.exceptions.CheckViolationError,
                asyncpg.exceptions.ForeignKeyViolationError,
            ) as exc:
                # DB-level semantic backstop (migration 019 trigger/constraints): anything the
                # typed pre-validation did not catch is still a fail-closed rejection, not a 500.
                return {"status": "rejected", "reason": "lineage_integrity_violation:" + str(exc)}
            replayed = inserted is None
            if replayed:
                existing = await conn.fetchrow(
                    "SELECT tenant_id, decision_id, decision_value_digest, decision_value, "
                    "field_id, decision_type, stage FROM decision_record WHERE decision_id=$1",
                    decision_id,
                )
                if existing is None or str(existing["tenant_id"]) != str(tenant_id):
                    raise ValueError("decision_id collision belongs to another tenant")
                # A replay is only a replay of the SAME record: a different version under an
                # existing decision_id was silently dropped and reported as success (409 now).
                mismatch = decision_replay_mismatch(existing, payload)
                if mismatch:
                    return {"status": "conflict", "reason": mismatch}
                stored_digest = existing["decision_value_digest"]
            else:
                await emit_outbox_event(
                    conn,
                    tenant_id=tenant_id,
                    event_type="DECISION_RECORDED",
                    aggregate_type="decision_record",
                    aggregate_id=decision_id,
                    payload={"field_id": payload.field_id, "decision_type": payload.decision_type},
                )
                stored_digest = decision_value_digest(payload.decision_value)
            # Read the stored identity after insert/replay; never mint in a response.
            # JSON projection is compatible with pre-036 rows/schema during rollout.
            correlation_id = await conn.fetchval(
                "SELECT to_jsonb(d)->>'correlation_id' FROM decision_record d "
                "WHERE tenant_id=$1::uuid AND decision_id=$2",
                tenant_id,
                decision_id,
            )
        # The version a reviewer will be shown — the stored one on replay, never recomputed from
        # a replayed payload that may differ (035).
        return {
            "decision_id": decision_id,
            "replayed": replayed,
            "decision_value_digest": stored_digest,
            "correlation_id": correlation_id,
        }
    finally:
        await conn.close()


async def persist_dispatch_decision(
    *, tenant_id: str, payload: Any, decision_id: str
) -> dict[str, Any]:
    sealed = _require_persisted_advice_receipt(
        "command", tenant_id=tenant_id, payload=payload, decision_id=decision_id
    )
    conn = await _connect()
    try:
        async with conn.transaction():
            # v167: bind tenant then propagate the full digest server-side from the head row.
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            content_digest = await _lookup_content_digest(
                conn, tenant_id=tenant_id, decision_id=decision_id
            )
            # A signed dispatch is written once. Its state may advance later, and neither a replay
            # nor an unsigned write that names its id puts it back, whether or not the signature
            # can be checked now.
            state = await conn.fetchval(
                """
                INSERT INTO dispatch_decisions
                  (decision_id, tenant_id, recommendation_id, action_type, risk_level,
                   field_id, state, command, created_by, content_digest)
                VALUES ($1, $2::uuid, $3, $4, $5, $6, $7, $8::jsonb, $9, $10)
                ON CONFLICT (decision_id) DO UPDATE SET
                  state = EXCLUDED.state,
                  content_digest = COALESCE(EXCLUDED.content_digest, dispatch_decisions.content_digest)
                WHERE NOT COALESCE(dispatch_decisions.command -> 'advice_audit_receipt'
                                   ?| ARRAY['owner_signature', 'body_sha256'], false)
                RETURNING state
                """,
                decision_id,
                tenant_id,
                payload.recommendation_id,
                payload.action_type,
                payload.risk_level,
                payload.field_id,
                payload.state,
                _json(payload.command),
                payload.created_by,
                content_digest,
            )
            if not sealed and state is None:
                return {"status": "conflict", "reason": "signed_dispatch_immutable"}
            if sealed and state is None:
                existing = await conn.fetchrow(
                    """
                    SELECT state,
                           recommendation_id = $3 AND action_type = $4 AND risk_level = $5
                           AND field_id IS NOT DISTINCT FROM $6
                           AND command IS NOT DISTINCT FROM $7::jsonb
                           AND created_by IS NOT DISTINCT FROM $8 AS same
                      FROM dispatch_decisions
                     WHERE tenant_id=$1::uuid AND decision_id=$2
                    """,
                    tenant_id,
                    decision_id,
                    payload.recommendation_id,
                    payload.action_type,
                    payload.risk_level,
                    payload.field_id,
                    _json(payload.command),
                    payload.created_by,
                )
                if existing is None or not existing["same"]:
                    return {"status": "conflict", "reason": "decision_id_payload_mismatch"}
                return {"decision_id": decision_id, "replayed": True, "state": existing["state"]}
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="DISPATCH_DECISION_RECORDED",
                aggregate_type="dispatch_decisions",
                aggregate_id=decision_id,
                payload={"recommendation_id": payload.recommendation_id, "state": payload.state},
            )
        if sealed:
            return {"decision_id": decision_id, "replayed": False, "state": state}
        return {"decision_id": decision_id}
    finally:
        await conn.close()


_OUTCOME_OWNER_LABELS = {
    "irrigation": ("recommended_irrigation_mm", "actual_irrigation_mm"),
    "stress": ("predicted_stress_days", "observed_stress_days"),
    "yield": ("expected_yield_t_ha", "actual_yield_t_ha"),
    "water_budget": ("season_budget_mm", "actual_water_used_mm"),
}


def _owner_planned_label(document, label):
    """Find the same first non-empty stored label (root, then breadth-first depth 2)."""
    decoded = _jsonish(document)
    level = [decoded] if isinstance(decoded, dict) else []
    for _ in range(3):
        nested = []
        for node in level:
            if node.get(label) is not None:
                return node[label]
            nested.extend(value for value in node.values() if isinstance(value, dict))
        level = nested
    return None


def _same_outcome_label(a, b):
    if a is None or b is None or isinstance(a, bool) or isinstance(b, bool):
        return False
    try:
        a, b = float(a), float(b)
    except (TypeError, ValueError, OverflowError):
        return False
    return math.isfinite(a) and math.isfinite(b) and abs(a - b) <= 1e-6


def _owner_verified_outcome(parent, payload, provenance):
    """Recompute comparisons, never trusting caller success, counts or status.

    This binds planned numbers to the immutable tenant-owned head. Actual values
    remain reported observations, not proof of their physical authenticity.
    """
    if parent is None or not parent["field_id"] or parent["field_id"] != payload.field_id:
        return None
    sources = provenance.get("planned_sources")
    if not isinstance(sources, dict):
        return None
    planned, actual = {}, {}
    for name, actual_name in _OUTCOME_OWNER_LABELS.values():
        for document, numeric, key in (
            (payload.planned, planned, name),
            (payload.actual, actual, actual_name),
        ):
            value = document.get(key)
            if value is None:
                continue
            if isinstance(value, bool) or not isinstance(value, (int, float)):
                return None
            try:
                value = float(value)
            except (TypeError, ValueError, OverflowError):
                return None
            if (
                not math.isfinite(value)
                or value < 0
                or (key.endswith("stress_days") and not value.is_integer())
            ):
                return None
            numeric[key] = value
    for name, actual_name in _OUTCOME_OWNER_LABELS.values():
        if actual_name not in actual:
            continue
        stored_value = _owner_planned_label(parent["decision_value"], name)
        if name not in planned and stored_value is None:
            continue  # no comparison is possible, and none was claimed
        if sources.get(name) != "decision_record" or not _same_outcome_label(
            stored_value, planned.get(name)
        ):
            return None
        # A caller inside tolerance cannot shift the comparison threshold: use the head.
        value = float(stored_value)
        if value < 0 or (name.endswith("stress_days") and not value.is_integer()):
            return None
        planned[name] = value
    try:
        result = measure_outcome(planned, actual)
        validate_finite_result(result)
    except (ValueError, OverflowError, ZeroDivisionError):
        return None
    success = derive_success(result["metrics"])
    return (result, success) if success is not None else None


def _unsettle_outcome_metrics(metrics):
    """Retain diagnostic comparisons, but never let them count as learning evidence."""
    if isinstance(metrics.get("metrics"), list):
        metrics["metrics"] = [
            {
                **item,
                "comparison_status": item.get("status"),
                "status": "needs_data",
                "comparison_label_ar": item.get("label_ar"),
                "label_ar": "مقارنة غير معتمدة: قيمة مخططة غير متحققة",
            }
            if isinstance(item, dict) and item.get("status") != "needs_data"
            else item
            for item in metrics["metrics"]
        ]
    metrics.update(n_evaluated=0, n_success=0, success_flags=[], data_completeness=0.0)


def _historical_owner_outcome(canonical, parent, payload, provenance):
    """A historical receipt is re-readable only with an older matching owner head."""
    if (
        provenance is None
        or provenance.get("requested_decision_id") is None
        or provenance.get("decision_link_status") != "linked"
    ):
        raise ValueError("outcome_replay_provenance_unavailable")
    if (
        canonical["decision_id"] != payload.decision_id
        or canonical["field_id"] != payload.field_id
        or canonical["region"] != payload.region
    ):
        raise ValueError("outcome_replay_scope_mismatch")
    if (
        parent is None
        or not parent["field_id"]
        or parent["field_id"] != canonical["field_id"]
        or parent["created_at"] is None
        or canonical["created_at"] is None
        or parent["created_at"] > canonical["created_at"]
    ):
        raise ValueError("outcome_replay_provenance_unavailable")
    historical_metrics = canonical["metrics"] if isinstance(canonical["metrics"], dict) else {}
    metrics = measure_outcome({}, {})
    metrics["historical_provenance"] = "unavailable"
    return {
        **canonical,
        "historical_success": canonical["success"],
        "historical_metrics": historical_metrics,
        "success": None,
        "metrics": metrics,
        "planned_sources": None,
        "decision_link_status": "unavailable",
    }


async def persist_outcome_record(
    *, tenant_id: str, payload: Any, outcome_id: str
) -> dict[str, Any]:
    metrics = dict(payload.metrics or {})
    # This marker is owner-created; never accept it from a caller.
    metrics.pop("owner_direct_scope", None)
    direct_scope = {
        "decision_id": payload.decision_id,
        "field_id": payload.field_id,
        "region": payload.region,
    }
    success = None
    provenance = metrics.get("outcome_provenance")
    marked = isinstance(provenance, dict) and provenance.get("version") == 1
    scope_keys = ("requested_decision_id", "field_id", "region", "decision_link_status")
    if marked and (
        not all(key in provenance for key in scope_keys)
        or provenance["field_id"] != payload.field_id
        or provenance["region"] != payload.region
        or provenance["decision_link_status"] not in ("linked", "unlinked")
        or (
            provenance["requested_decision_id"] is not None
            and provenance["requested_decision_id"] != payload.decision_id
        )
        or (
            provenance["decision_link_status"] == "linked"
            and provenance["requested_decision_id"] is None
        )
    ):
        raise ValueError("outcome_replay_scope_mismatch")
    conn = await _connect()
    try:
        async with conn.transaction():
            # v167: bind tenant then propagate the full digest server-side from the head row.
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            content_digest = await _lookup_content_digest(
                conn, tenant_id=tenant_id, decision_id=payload.decision_id
            )
            parent = await conn.fetchrow(
                "SELECT field_id, decision_value, created_at FROM decision_record "
                "WHERE tenant_id=$1::uuid AND decision_id=$2",
                tenant_id,
                payload.decision_id,
            )
            if not marked:
                # Old direct SoR clients have no attested source/scope. Store the observation,
                # not an unverified settled learning label; mirror-only mode never reaches here.
                _unsettle_outcome_metrics(metrics)
                metrics["owner_label_verification"] = "unavailable"
                metrics["owner_direct_scope"] = direct_scope
                metrics.pop("outcome_provenance", None)
            else:
                computed = (
                    _owner_verified_outcome(parent, payload, provenance)
                    if provenance.get("settlement") == "settled"
                    and provenance.get("decision_link_status") == "linked"
                    and not provenance.get("unverified_metrics")
                    else None
                )
                if computed is None:
                    _unsettle_outcome_metrics(metrics)
                    provenance = {
                        **provenance,
                        "owner_label_verification": "unverified",
                        "settlement": "unverified",
                    }
                else:
                    measured, success = computed
                    metrics.update(measured)
                    provenance = {**provenance, "owner_label_verification": "verified"}
                metrics["outcome_provenance"] = provenance
            inserted = await conn.fetchrow(
                """
                INSERT INTO outcome_record
                  (outcome_id, tenant_id, decision_id, field_id, region, planned, actual,
                   metrics, success, created_by, idempotency_key, content_digest)
                VALUES ($1, $2::uuid, $3, $4, $5, $6::jsonb, $7::jsonb, $8::jsonb, $9, $10, $11, $12)
                ON CONFLICT (tenant_id, idempotency_key) WHERE idempotency_key IS NOT NULL
                DO NOTHING
                RETURNING outcome_id, created_at
                """,
                outcome_id,
                tenant_id,
                payload.decision_id,
                payload.field_id,
                payload.region,
                _json(payload.planned),
                _json(payload.actual),
                _json(metrics),
                success,
                payload.created_by,
                payload.idempotency_key,
                content_digest,
            )
            replayed = inserted is None
            canonical_outcome_id = inserted["outcome_id"] if inserted is not None else None
            canonical = {
                "decision_id": payload.decision_id,
                "outcome_id": canonical_outcome_id,
                "created_at": inserted["created_at"] if inserted is not None else None,
                "field_id": payload.field_id,
                "region": payload.region,
                "planned": payload.planned,
                "actual": payload.actual,
                "metrics": metrics,
                "success": success,
                "created_by": payload.created_by,
            }
            if replayed:
                if not payload.idempotency_key:
                    raise RuntimeError("outcome insert conflicted without idempotency identity")
                existing = await conn.fetchrow(
                    "SELECT outcome_id, decision_id, field_id, region, planned, actual, "
                    "metrics, success, created_by, created_at FROM outcome_record "
                    "WHERE tenant_id=$1::uuid AND idempotency_key=$2",
                    tenant_id,
                    payload.idempotency_key,
                )
                if existing is None:
                    raise RuntimeError("outcome idempotency conflict row disappeared")
                canonical_outcome_id = existing["outcome_id"]
                canonical = {
                    **dict(existing),
                    **{key: _jsonish(existing[key]) for key in ("planned", "actual", "metrics")},
                }
                recorded = (
                    canonical["metrics"].get("outcome_provenance")
                    if isinstance(canonical["metrics"], dict)
                    else None
                )
                recorded_marked = isinstance(recorded, dict) and recorded.get("version") == 1
                recorded_direct = (
                    canonical["metrics"].get("owner_direct_scope")
                    if isinstance(canonical["metrics"], dict)
                    else None
                )
                if recorded_direct is not None:
                    if (
                        marked
                        or recorded is not None
                        or recorded_direct != direct_scope
                        or canonical["success"] is not None
                        or canonical["metrics"].get("owner_label_verification") != "unavailable"
                        or canonical["metrics"].get("n_evaluated") != 0
                        or canonical["metrics"].get("n_success") != 0
                        or canonical["metrics"].get("success_flags") != []
                        or any(canonical[key] != value for key, value in direct_scope.items())
                    ):
                        raise ValueError("outcome_replay_scope_mismatch")
                elif recorded is None:
                    canonical = _historical_owner_outcome(
                        canonical, parent, payload, provenance if marked else None
                    )
                else:
                    if (
                        not marked
                        or not recorded_marked
                        or not all(key in recorded for key in scope_keys)
                    ):
                        raise ValueError("outcome_replay_provenance_unavailable")
                    if (
                        any(
                            key not in provenance or recorded[key] != provenance[key]
                            for key in scope_keys
                        )
                        or canonical["field_id"] != recorded["field_id"]
                        or canonical["region"] != recorded["region"]
                        or (
                            recorded["requested_decision_id"] is not None
                            and canonical["decision_id"] != recorded["requested_decision_id"]
                        )
                    ):
                        raise ValueError("outcome_replay_scope_mismatch")
            else:
                await emit_outbox_event(
                    conn,
                    tenant_id=tenant_id,
                    event_type="OUTCOME_RECORDED",
                    aggregate_type="outcome_record",
                    aggregate_id=canonical_outcome_id,
                    payload={"decision_id": payload.decision_id, "success": success},
                )
        return {"outcome_id": canonical_outcome_id, "replayed": replayed, "outcome": canonical}
    finally:
        await conn.close()


def _recommendation_outcome_request_hash(payload: Any) -> str:
    metadata = dict(payload.metadata or {})
    metadata.pop("idempotency_key", None)
    canonical = {
        "recommendation_id": payload.recommendation_id,
        "decision_id": payload.decision_id,
        "field_id": payload.field_id,
        "season_id": payload.season_id,
        "outcome": payload.outcome,
        "confidence": payload.confidence,
        "metadata": metadata,
    }
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":"), default=str).encode("utf-8")
    ).hexdigest()


async def _reconcile_harvest_receipt(
    conn, tenant_id: str, payload: Any, metadata: dict, idem: str | None, request_hash: str
) -> int | None:
    """Match only verified deliveries. General observations retain independent identity.

    The caller holds the same transaction lock as the platform writer. Preserve the hash
    of the incoming receipt even when acceptance comes from a pending observation.
    """
    from decimal import ROUND_HALF_UP, Decimal

    actual = metadata.get("actual_yield_t_ha")
    predicted = metadata.get("predicted_yield_t_ha")
    if (
        not re.fullmatch(r"harvest:[0-9a-f]{64}", str(idem))
        or not re.fullmatch(r"[0-9a-f]{64}", str(metadata.get("harvest_digest")))
        or payload.outcome != "actual_recorded"
        or not all(
            (
                payload.recommendation_id,
                payload.field_id,
                payload.season_id,
                metadata.get("crop"),
                metadata.get("farm_id"),
            )
        )
        or metadata.get("matured_within_lag") is not True
        or any(
            isinstance(value, bool)
            or not isinstance(value, (float, int))
            or not 0 <= value <= 99999.999
            for value in (actual, predicted)
        )
    ):
        raise ValueError("invalid_verified_harvest_receipt")

    prior = await conn.fetchrow(
        "SELECT outcome_id, request_hash FROM recommendation_outcomes "
        "WHERE tenant_id=$1::uuid AND idempotency_key=$2",
        tenant_id,
        idem,
    )
    if prior:
        if prior["request_hash"] != request_hash:
            raise ValueError("idempotency_key reused with different recommendation-outcome payload")
        return prior["outcome_id"]

    history = await conn.fetch(
        """SELECT outcome_id, field_id, farm_id, season_id, crop, actual_yield_t_ha, accepted,
                  predicted_yield_t_ha, matured_within_lag
           FROM recommendation_outcomes
           WHERE tenant_id=$1::uuid AND recommendation_id=$2
           ORDER BY issued_at DESC, outcome_id DESC FOR UPDATE""",
        tenant_id,
        payload.recommendation_id,
    )
    completed = None
    # Match the numeric(8,3) storage precision, including a half unit at the last place.
    expected = Decimal(str(actual)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    forecast = Decimal(str(predicted)).quantize(Decimal("0.001"), rounding=ROUND_HALF_UP)
    for row in history:
        if (
            row["field_id"] != payload.field_id
            or row["crop"] != metadata["crop"]
            or row["farm_id"] not in (None, metadata["farm_id"])
            or row["season_id"] not in (None, payload.season_id)
        ):
            raise ValueError("existing_outcome_scope_mismatch")
        if row["actual_yield_t_ha"] is not None:
            if Decimal(str(row["actual_yield_t_ha"])) != expected:
                raise ValueError("outcome_already_recorded")
            if (
                not row["matured_within_lag"]
                or row["predicted_yield_t_ha"] is None
                or Decimal(str(row["predicted_yield_t_ha"])) != forecast
            ):
                raise ValueError("existing_outcome_labels_unverified")
            if completed is not None:
                # A verified delivery cannot choose between earlier measurements
                # or silently bind just the newest one to this harvest.
                raise ValueError("ambiguous_outcome")
            completed = row
    if completed is not None:
        if completed["season_id"] is None:
            await conn.execute(
                """UPDATE recommendation_outcomes SET season_id=$3, farm_id=COALESCE(farm_id,$4)
                   WHERE tenant_id=$1::uuid AND outcome_id=$2 AND season_id IS NULL""",
                tenant_id,
                completed["outcome_id"],
                payload.season_id,
                metadata["farm_id"],
            )
        return completed["outcome_id"]

    metadata["accepted"] = bool(history and history[0]["accepted"])
    return None


async def persist_recommendation_outcome(*, tenant_id: str, payload: Any) -> dict[str, Any]:
    """Persist without collapsing distinct observations for one recommendation.

    ``outcome_id`` is row identity. ``idempotency_key`` is replay identity when supplied.
    A replay with identical content returns the original outcome_id; reuse of the same key
    for different content fails closed instead of silently overwriting history.
    """
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            content_digest = await _lookup_content_digest(
                conn, tenant_id=tenant_id, decision_id=payload.decision_id
            )
            metadata = dict(payload.metadata or {})
            idem = payload.idempotency_key or metadata.get("idempotency_key")
            request_hash = _recommendation_outcome_request_hash(payload)
            if payload.recommendation_id is not None:
                await conn.execute(
                    "SELECT pg_advisory_xact_lock(hashtext($1))",
                    f"reco-outcome:{tenant_id}:{payload.recommendation_id}",
                )
            if metadata.get("source") == "verified_harvest":
                observed = await _reconcile_harvest_receipt(
                    conn, tenant_id, payload, metadata, idem, request_hash
                )
                if observed is not None:
                    return {
                        "recommendation_id": payload.recommendation_id,
                        "outcome_id": observed,
                        "replayed": True,
                    }
            row = await conn.fetchrow(
                """
                INSERT INTO recommendation_outcomes
                  (tenant_id, recommendation_id, decision_id, field_id, season_id, outcome,
                   confidence, metadata, content_digest, idempotency_key, request_hash,
                   farm_id, crop, predicted_yield_t_ha, actual_yield_t_ha, accepted,
                   matured_within_lag, outcome_recorded_at)
                VALUES ($1::uuid, $2, $3, $4, $5, $6, $7, $8::jsonb, $9, $10, $11,
                        $12, $13, $14, $15::numeric, $16, $17,
                        CASE WHEN $15::numeric IS NOT NULL THEN now() ELSE NULL END)
                ON CONFLICT (tenant_id, idempotency_key) WHERE idempotency_key IS NOT NULL
                DO NOTHING
                RETURNING outcome_id, request_hash
                """,
                tenant_id,
                payload.recommendation_id,
                payload.decision_id,
                payload.field_id,
                payload.season_id,
                payload.outcome,
                payload.confidence,
                _json(metadata),
                content_digest,
                idem,
                request_hash,
                metadata.get("farm_id"),
                metadata.get("crop"),
                metadata.get("predicted_yield_t_ha"),
                metadata.get("actual_yield_t_ha"),
                bool(metadata.get("accepted", False)),
                bool(metadata.get("matured_within_lag", False)),
            )
            replayed = False
            if row is None:
                if not idem:
                    raise RuntimeError(
                        "recommendation outcome insert returned no row without idempotency key"
                    )
                row = await conn.fetchrow(
                    "SELECT outcome_id, request_hash FROM recommendation_outcomes "
                    "WHERE tenant_id=$1::uuid AND idempotency_key=$2",
                    tenant_id,
                    idem,
                )
                if row is None:
                    raise RuntimeError("idempotency conflict row disappeared")
                if row["request_hash"] != request_hash:
                    raise ValueError(
                        "idempotency_key reused with different recommendation-outcome payload"
                    )
                replayed = True
            outcome_id = row["outcome_id"]
            if not replayed:
                await emit_outbox_event(
                    conn,
                    tenant_id=tenant_id,
                    event_type="RECOMMENDATION_OUTCOME_RECORDED",
                    aggregate_type="recommendation_outcomes",
                    aggregate_id=str(outcome_id),
                    payload={
                        "recommendation_id": payload.recommendation_id,
                        "decision_id": payload.decision_id,
                        "outcome": payload.outcome,
                        "outcome_id": outcome_id,
                    },
                )
        return {
            "recommendation_id": payload.recommendation_id,
            "outcome_id": outcome_id,
            "replayed": replayed,
        }
    finally:
        await conn.close()


async def read_outcomes_for_reconcile(
    *, tenant_id: str, field_id: str | None = None, season_id: str | None = None
) -> tuple[list[dict[str, Any]], list[dict[str, Any]]]:
    """يقرأ صفوف مصدرَي النتائج (tenant-scoped) لتغذية المُصالِح النقيّ (P1-13a).

    ``SELECT *`` عمداً — المُصالِح متسامح مع الأعمدة، فلا نُثبّت أسماءً قد تختلف بين نسخ المخطّط.
    تُنسب نتيجة التنفيذ إلى موسم رأس قرارها عند تصفية موسم محدد.

    The reconciler keeps the FIRST row it sees per decision_id (``setdefault``), so the row
    order decides which outcome wins when a decision has several. Both reads are therefore
    ordered latest-first, by time then id: without ``ORDER BY`` PostgreSQL returns heap order,
    which changes with updates, vacuum and plans, and the winning outcome was nondeterministic.
    """
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            orows = await conn.fetch(
                """SELECT o.* FROM outcome_record o
                   LEFT JOIN decision_record d ON d.tenant_id=o.tenant_id AND d.decision_id=o.decision_id
                   WHERE o.tenant_id=$1::uuid
                     AND ($2::text IS NULL OR (
                       COALESCE(o.field_id,d.field_id)=$2 AND (d.field_id IS NULL OR d.field_id=$2)))
                     AND ($3::text IS NULL OR (
                       COALESCE(d.season_id, d.decision_value->>'season_id')=$3
                       AND (d.decision_value->>'season_id' IS NULL OR d.season_id IS NULL
                            OR d.season_id=d.decision_value->>'season_id')))
                   ORDER BY o.created_at DESC, o.outcome_id DESC""",
                tenant_id,
                field_id,
                season_id,
            )
            rrows = await conn.fetch(
                "SELECT * FROM recommendation_outcomes "
                "WHERE tenant_id=$1::uuid AND ($2::text IS NULL OR field_id=$2) "
                "AND ($3::text IS NULL OR season_id=$3) "
                "ORDER BY COALESCE(outcome_recorded_at, issued_at) DESC, outcome_id DESC",
                tenant_id,
                field_id,
                season_id,
            )
            return [dict(r) for r in orows], [dict(r) for r in rrows]
    finally:
        await conn.close()


class LearningUpdateConflict(Exception):
    """The update id is already stored with a different identity (or by another tenant)."""

    detail = "learning_update_id_conflict"


class LearningUpdateReviewInvalid(ValueError):
    """The supplied agronomic review breaks the stored review rules (v234 / service 039)."""


class LearningUpdateSourceTypeInvalid(ValueError):
    """The platform's v151 constraint rejected this learning source."""


class LearningUpdateIncomplete(ValueError):
    """A field the platform's table holds NOT NULL is missing (this service's own allows it)."""


class LearningUpdateReviewUnavailable(RuntimeError):
    """A review was supplied but this schema has no review columns yet (service migration 039)."""


class LearningUpdateEvidenceInvalid(LearningUpdateConflict):
    """A ``veg_`` evidence id that does not resolve to this tenant's snapshot (or field).

    A conflict subclass so the endpoint's existing 409 handler answers it, with ``detail``
    naming the reason (``unknown_evidence_snapshot`` / ``evidence_snapshot_field_mismatch``)."""

    def __init__(self, reason: str) -> None:
        super().__init__(reason)
        self.reason = reason
        self.detail = reason


# What a learning update *is*: changing any of these under a stored id is a conflict.
_LEARNING_IDENTITY_COLUMNS = (
    "model_id",
    "feature_set_id",
    "learning_rate",
    "sample_count",
    "label_summary",
    "field_id",
    "season_id",
    "recommendation_id",
    "decision_id",
    "evidence_snapshot_id",
)
# What may change on a resend: the set the platform's local writer updates on
# ON CONFLICT (tenant_id, update_id) (the action and drift, the source, and the agronomic review),
# except traceability_status, which this service computes per request and returns in its reply
# rather than storing.
_LEARNING_MUTABLE_COLUMNS = ("action", "drift_score", "source_type", "source_id")
_LEARNING_REVIEW_COLUMNS = ("review_status", "agronomically_approved", "agronomic_review")
_JSONB_COLUMNS = frozenset({"label_summary", "agronomic_review"})
_REVIEW_COLUMNS_SQL = (
    "SELECT count(*) = 3 FROM pg_attribute WHERE attrelid = to_regclass('online_learning_updates') "
    "AND attname IN ('review_status', 'agronomically_approved', 'agronomic_review') "
    "AND NOT attisdropped"
)
_learning_review_columns_present = False


async def _learning_review_columns(conn: Any) -> bool:
    """Whether 039 (or the shared v234) has run. Only presence is cached: a later 039 counts.

    Migrations here are forward-only: 039 has no down script, so a column that was present is
    never expected to disappear while the process runs, and caching ``True`` is safe."""
    global _learning_review_columns_present
    if not _learning_review_columns_present:
        _learning_review_columns_present = bool(await conn.fetchval(_REVIEW_COLUMNS_SQL))
    return _learning_review_columns_present


def _placeholders(columns: tuple[str, ...], first_param: int) -> str:
    return ", ".join(
        f"${first_param + i}{'::jsonb' if c in _JSONB_COLUMNS else ''}"
        for i, c in enumerate(columns)
    )


def _same_columns_sql(columns: tuple[str, ...], first_param: int) -> str:
    return " AND ".join(
        f"{c} IS NOT DISTINCT FROM ${first_param + i}{'::jsonb' if c in _JSONB_COLUMNS else ''}"
        for i, c in enumerate(columns)
    )


def _learning_check_violation(
    exc: Exception,
) -> LearningUpdateReviewInvalid | LearningUpdateSourceTypeInvalid | None:
    name = str(getattr(exc, "constraint_name", "") or "")
    # Only the shared schema restricts source_type. Resolve evidence before
    # storage as usual, and translate only the constraint the database reports.
    if (
        name == "chk_oluj_source_type"
        and getattr(exc, "table_name", None) == "online_learning_updates"
    ):
        return LearningUpdateSourceTypeInvalid()
    if name.startswith("chk_oluj_agronomic"):
        return LearningUpdateReviewInvalid(name)
    return None


async def persist_learning_update(
    *, tenant_id: str, payload: Any, update_id: str, traceability_status: str
) -> dict[str, Any]:
    """Store a learning update, upserted per tenant like the platform's local writer.

    Returns ``write``: ``inserted`` for a new id; ``updated`` when the same tenant resends the
    same update (identity unchanged) with a new action, drift, source or review; ``unchanged``
    for an exact resend (``replayed``, no second outbox event). ``review_status`` and
    ``agronomically_approved`` are read from the stored row, never echoed from the request.
    Before migration 039 an unreviewed update is still stored and a review is refused
    (``LearningUpdateReviewUnavailable``) rather than dropped.
    """
    if traceability_status == "rejected_untraceable":
        raise ValueError("learning update must be traceable to source_type/source_id or lineage id")
    import asyncpg  # lazy like _connect(): only reachable when SoR/asyncpg is available

    review_status = getattr(payload, "review_status", None) or "unreviewed"
    approved = bool(getattr(payload, "agronomically_approved", False))
    review_doc = getattr(payload, "agronomic_review", None)
    identity = (
        payload.model_id,
        payload.feature_set_id,
        payload.learning_rate,
        payload.sample_count,
        _json(payload.label_summary),
        payload.field_id,
        payload.season_id,
        payload.recommendation_id,
        payload.decision_id,
        payload.evidence_snapshot_id,
    )
    review = (review_status, approved, _json(review_doc) if review_doc is not None else None)
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            has_review = await _learning_review_columns(conn)
            if not has_review and (
                review_status != "unreviewed" or approved or review_doc is not None
            ):
                raise LearningUpdateReviewUnavailable(
                    "online_learning_updates has no review columns"
                )
            mutable_columns = _LEARNING_MUTABLE_COLUMNS + (
                _LEARNING_REVIEW_COLUMNS if has_review else ()
            )
            mutable = (
                payload.action,
                payload.drift_score,
                payload.source_type,
                payload.source_id,
            ) + (review if has_review else ())
            returning = (
                "RETURNING review_status, agronomically_approved"
                if has_review
                else "RETURNING 'unreviewed' AS review_status, false AS agronomically_approved"
            )
            # A vegetation-namespaced evidence id claims to be evidence this service holds: it is
            # resolved as on verify-outcome (this tenant's snapshot, of the decision's field when
            # the decision is known) before anything is stored. The one exemption is a true
            # replay: this tenant's row under this update_id already holds every identity column
            # (the evidence id included) AND every mutable column (action, drift, source, review)
            # as sent, so the request stores nothing and is answered ``unchanged``. A resend that
            # would change any mutable column writes the row, so its evidence is resolved and an
            # unresolved id is refused (409) even on a row stored before resolution existed.
            reason = await _outcome_evidence_reference_error(
                conn,
                tenant_id=tenant_id,
                evidence_snapshot_id=payload.evidence_snapshot_id,
                decision_id=payload.decision_id,
            )
            # FOR UPDATE: the matching row stays locked until this transaction ends, so no other
            # writer (the platform's local writer shares the table) can change a mutable column
            # between this exemption and the write below.
            if reason and not await conn.fetchval(
                "SELECT 1 FROM online_learning_updates "
                "WHERE update_id = $1 AND tenant_id = $2::uuid AND "
                f"{_same_columns_sql(_LEARNING_IDENTITY_COLUMNS, 3)} AND "
                f"{_same_columns_sql(mutable_columns, 3 + len(_LEARNING_IDENTITY_COLUMNS))} "
                "FOR UPDATE",
                update_id,
                tenant_id,
                *identity,
                *mutable,
            ):
                raise LearningUpdateEvidenceInvalid(reason)
            columns = _LEARNING_IDENTITY_COLUMNS + mutable_columns
            # No conflict target: this table's unique key is ``update_id`` in this service's own
            # schema (001) but ``(tenant_id, update_id)`` in the shared database, where the
            # platform's v119 creates the table first and 001's CREATE IF NOT EXISTS is a no-op.
            # ``ON CONFLICT (update_id)`` matched no index there and failed with 42P10 on every
            # call; a bare DO NOTHING followed by a tenant-bound lookup works against either key.
            try:
                inserted = await conn.fetchrow(
                    f"INSERT INTO online_learning_updates (update_id, tenant_id, "
                    f"{', '.join(columns)}) VALUES ($1, $2::uuid, {_placeholders(columns, 3)}) "
                    f"ON CONFLICT DO NOTHING {returning}",
                    update_id,
                    tenant_id,
                    *identity,
                    *mutable,
                )
            except asyncpg.exceptions.CheckViolationError as exc:
                raise (_learning_check_violation(exc) or exc) from None
            except asyncpg.exceptions.NotNullViolationError as exc:
                raise LearningUpdateIncomplete(exc.column_name) from None
            if inserted is not None:
                write = "inserted"
                stored = inserted
            else:
                # The id is taken. The lookup is bound to this tenant explicitly (RLS is not on
                # this table in every schema), so an id held by another tenant (this service's own
                # schema keys on update_id alone) reads as a conflict, never as this tenant's row.
                first_mutable = 3 + len(_LEARNING_IDENTITY_COLUMNS)
                existing = await conn.fetchrow(
                    f"SELECT ({_same_columns_sql(_LEARNING_IDENTITY_COLUMNS, 3)}) AS same_identity, "
                    f"({_same_columns_sql(mutable_columns, first_mutable)}) AS same_mutable, "
                    f"{returning.removeprefix('RETURNING ')} FROM online_learning_updates "
                    "WHERE update_id = $1 AND tenant_id = $2::uuid FOR UPDATE",
                    update_id,
                    tenant_id,
                    *identity,
                    *mutable,
                )
                if existing is None or not existing["same_identity"]:
                    raise LearningUpdateConflict(update_id)
                if existing["same_mutable"]:
                    return {
                        "update_id": update_id,
                        "replayed": True,
                        "write": "unchanged",
                        "review_status": existing["review_status"],
                        "agronomically_approved": existing["agronomically_approved"],
                    }
                assignments = ", ".join(
                    f"{c} = ${3 + i}{'::jsonb' if c in _JSONB_COLUMNS else ''}"
                    for i, c in enumerate(mutable_columns)
                )
                try:
                    stored = await conn.fetchrow(
                        f"UPDATE online_learning_updates SET {assignments} "
                        f"WHERE update_id = $1 AND tenant_id = $2::uuid {returning}",
                        update_id,
                        tenant_id,
                        *mutable,
                    )
                except asyncpg.exceptions.CheckViolationError as exc:
                    raise (_learning_check_violation(exc) or exc) from None
                write = "updated"
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="LEARNING_UPDATE_RECORDED",
                aggregate_type="online_learning_updates",
                aggregate_id=update_id,
                payload={
                    "model_id": payload.model_id,
                    "traceability_status": traceability_status,
                    "write": write,
                    "review_status": stored["review_status"],
                },
            )
        return {
            "update_id": update_id,
            "replayed": False,
            "write": write,
            "review_status": stored["review_status"],
            "agronomically_approved": stored["agronomically_approved"],
        }
    finally:
        await conn.close()


async def emit_outbox_event(
    conn: Any,
    *,
    tenant_id: str,
    event_type: str,
    aggregate_type: str,
    aggregate_id: str,
    payload: dict[str, Any],
) -> None:
    await conn.execute(
        """
        INSERT INTO decision_outbox_events
          (event_id, tenant_id, event_type, aggregate_type, aggregate_id, payload, status)
        VALUES ('evt_' || replace(gen_random_uuid()::text, '-', ''), $1::uuid, $2, $3, $4, $5::jsonb, 'pending')
        """,
        tenant_id,
        event_type,
        aggregate_type,
        aggregate_id,
        _json(payload),
    )


# F-D01: no general-purpose outbox relay. task_relay.py only notifies on approved human
# irrigation requests. A stream acknowledgement never proves downstream delivery.
OUTBOX_TABLE = "decision_outbox_events"
OUTBOX_RELAY_IMPLEMENTED = False
OUTBOX_UNMEASURED_REASONS = frozenset(
    {
        "not_system_of_record",
        "database_not_ready",
        "database_unavailable",
        "row_level_security_hides_other_tenants",
        "query_failed",
    }
)


def outbox_state(
    *,
    measured: bool = False,
    pending_count: int | None = None,
    oldest_pending_age_seconds: int | None = None,
    reason: str | None = None,
) -> dict[str, Any]:
    """The backlog block ``/readyz`` reports: aggregates and identifiers only.

    Never a payload, an event id, an aggregate id or a tenant id. ``measured`` is true only
    with a real count; otherwise the counts are ``None`` (not ``0``) and ``reason`` names why.
    """
    if measured:
        if pending_count is None or reason is not None:
            raise ValueError("a measured outbox state needs a count and no reason")
    elif reason not in OUTBOX_UNMEASURED_REASONS:
        raise ValueError(f"unknown unmeasured outbox reason: {reason!r}")
    return {
        "table": OUTBOX_TABLE,
        "relay_implemented": OUTBOX_RELAY_IMPLEMENTED,
        **(
            {"task_notifications": "jetstream_ack_only"}
            if os.getenv("DECISION_TASK_RELAY_ENABLED") == "1"
            else {}
        ),
        "delivery": "not_delivered",
        "measured": bool(measured),
        "pending_count": int(pending_count) if measured else None,
        "oldest_pending_age_seconds": (
            int(oldest_pending_age_seconds)
            if measured and oldest_pending_age_seconds is not None
            else None
        ),
        "reason": None if measured else reason,
    }


async def outbox_backlog() -> dict[str, Any]:
    """Read-only, time-bounded count of pending outbox rows and the age of the oldest.

    The table is under FORCE ROW LEVEL SECURITY (migrations 033/034): a role that cannot
    bypass row security sees no row unless ``app.current_tenant`` is bound, so an unbound count would read
    ``0`` and look healthy. The aggregate therefore runs only for a role that sees every tenant;
    any other role gets ``measured: false`` with the reason instead of that false zero. Defensive
    by construction: a failure yields an unmeasured state, never an exception or error text.
    """
    try:
        conn = await _connect()
    except Exception:  # noqa: BLE001 - a readiness probe must never raise
        return outbox_state(reason="database_unavailable")
    try:
        async with conn.transaction(readonly=True):
            await conn.execute("SET LOCAL statement_timeout = '2s'")
            sees_all = await conn.fetchval(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
            )
            if not sees_all:
                return outbox_state(reason="row_level_security_hides_other_tenants")
            row = await conn.fetchrow(
                "SELECT count(*) AS pending, "
                "EXTRACT(EPOCH FROM (clock_timestamp() - min(created_at))) AS oldest_age_seconds "
                "FROM decision_outbox_events WHERE status = 'pending'"
            )
    except Exception:  # noqa: BLE001 - a readiness probe must never raise or leak error text
        return outbox_state(reason="query_failed")
    finally:
        await conn.close()
    oldest = row["oldest_age_seconds"]
    return outbox_state(
        measured=True,
        pending_count=int(row["pending"]),
        oldest_pending_age_seconds=None if oldest is None else max(0, int(oldest)),
    )


def _authoritative_review(row: Any, *, replay: bool) -> dict[str, Any]:
    """Build the authoritative review result from a SAVED decision_reviews row (never from the
    request payload)."""
    reviewed_at = row["reviewed_at"]
    return {
        "status": "ok",
        "replay": replay,
        "authoritative": True,
        "persisted": True,
        "correlation_id": str(row["correlation_id"]) if row.get("correlation_id") else None,
        "decision_id": row["decision_id"],
        "previous_state": row["previous_state"],
        "state": row["new_state"],
        "review_id": row["review_id"],
        "reviewed_by": row["reviewed_by"],
        "reviewed_at": reviewed_at.isoformat()
        if hasattr(reviewed_at, "isoformat")
        else reviewed_at,
        "candidate_lineage_id": row["candidate_lineage_id"],
        # The version approved (035). ``get`` — a pre-035 row has no such column.
        "decision_value_digest": row.get("approved_decision_value_digest"),
    }


def _reviewed(row: Any, *, replay: bool) -> dict[str, Any]:
    """The review result plus the single-operator exception audit marker, read back from the
    saved (hash-bound) reason; ``None`` for an ordinary review."""
    return {
        **_authoritative_review(row, replay=replay),
        "self_approval": self_approval_audit_from_reason(row.get("reason")),
    }


def _request_hash(
    *,
    decision_id: str,
    action: str,
    new_state: str,
    reason: str | None,
    candidate_lineage_id: str,
    decision_value_digest: str | None,
    policy_version: str | None = None,
) -> str:
    """Stable hash of the semantic review request — drives idempotency replay vs conflict.
    The policy version the review was made under is part of the request: the same key replayed
    under another policy is a conflict, not a replay. ``None`` reproduces the pre-policy hash of
    reviews saved before the policy version was bound (replay compatibility only)."""
    request = {
        "decision_id": decision_id,
        "action": action,
        "new_state": new_state,
        "reason": reason or "",
        "candidate_lineage_id": candidate_lineage_id,
        "decision_value_digest": decision_value_digest,
    }
    if policy_version is not None:
        request["policy_version"] = policy_version
    blob = json.dumps(
        request,
        sort_keys=True,
        separators=(",", ":"),
    )
    return hashlib.sha256(blob.encode()).hexdigest()


async def review_decision(
    *,
    tenant_id: str,
    decision_id: str,
    action: str,
    new_state: str,
    reason: str | None,
    reviewed_by: str,
    candidate_lineage_id: str,
    idempotency_key: str,
    policy_version: str,
    decision_value_digest: str | None,
    self_approval_acknowledged: bool = False,
    self_approval_reason: str | None = None,
    reviewer_signed: bool = False,
) -> dict[str, Any]:
    """WX-10.7 — atomic ``pending_approval -> approved|rejected`` transition owned by
    decision-service, in ONE transaction: conditional UPDATE of the dedicated ``review_state``
    column + append-only audit row + outbox event. The evidence in ``decision_value`` is NEVER an
    operational state source and is NEVER mutated; only ``review_state`` transitions.

    Returns a classification dict: ``{status: "ok", authoritative, persisted, ...}`` on success
    (built from the saved audit row), or ``{status: "not_found"}`` / ``{status: "conflict",
    reason: ...}`` for fail-closed mapping. 0-row classification is tenant-scoped — it never
    reveals a decision that belongs to another tenant (no cross-tenant existence oracle).

    Separation of duties refuses a creator reviewing their own candidate unless the tenant-scoped
    single-operator exception (``evaluate_self_approval``) allows it; such an approval persists
    its audit marker in the review ``reason``, which the request_hash binds.

    A decision that carries an automatic run is approved only by a signed person other than its
    creator (``automatic_approval_refusal``). ``reviewer_signed`` says the reviewer comes from a
    verified access token; it defaults to no.
    """
    try:
        import asyncpg  # type: ignore

        unique_violation = asyncpg.exceptions.UniqueViolationError
    except ImportError as exc:  # pragma: no cover - deploy/runtime only
        raise RuntimeError("asyncpg is required when DECISION_SERVICE_SOR_ENABLED=true") from exc

    policy_version = (policy_version or "").strip()
    if not policy_version:
        # No "unspecified" default: a review records the policy it was made under (fail-closed).
        return {"status": "invalid", "reason": "policy_version is required"}
    if (reason or "").startswith(SELF_APPROVAL_REASON_PREFIX):
        # Only this function writes the self-approval audit marker; a caller may not forge one.
        return {"status": "invalid", "reason": "reason may not carry the self-approval marker"}

    from shared.security.specialty_authority import (
        specialist_approval_problem,
        specialty_enforcement_requested,
    )

    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            # (0) Separation of duties (DECISION_REQUIRE_SEPARATION_OF_DUTIES): the creator of a
            # candidate may not review it, unless the single-operator exception allows this
            # approval. A candidate without a recorded creator has no identity to compare and is
            # not refused here. The verdict is computed before the idempotency lookup because an
            # exception approval persists its audit marker in the hashed reason; the refusal is
            # applied after it, so a recorded review still replays as before.
            #
            # A specialist approval (F180-N04, ADR-0052; only while SAHOOL_SPECIALTY_ENFORCE is
            # on) is judged here too, on the row this transaction sees: its creator may never
            # approve it, an unknown creator or decision type is refused, and the
            # single-operator exception does not apply.
            verdict: dict[str, Any] | None = None
            specialist_refusal = None
            specialist = action == "approve" and specialty_enforcement_requested()
            if separation_of_duties_required() or specialist:
                candidate = await conn.fetchrow(
                    "SELECT created_by, decision_type, decision_value FROM decision_record "
                    "WHERE decision_id = $1 AND tenant_id = $2::uuid AND stage = 'candidate'",
                    decision_id,
                    tenant_id,
                )
                value = candidate["decision_value"] if candidate is not None else None
                if isinstance(value, str):
                    try:
                        value = json.loads(value)
                    except ValueError:
                        value = None
                if candidate is not None and specialist:
                    specialist_refusal = specialist_approval_problem(
                        {
                            "decision_type": candidate["decision_type"],
                            "decision_value": value,
                            "created_by": candidate["created_by"],
                        },
                        reviewed_by,
                    )
                if (
                    candidate is not None
                    and separation_of_duties_required()
                    and same_actor(candidate["created_by"], reviewed_by)
                ):
                    verdict = evaluate_self_approval(
                        tenant_id=tenant_id,
                        action=action,
                        decision_type=candidate["decision_type"],
                        decision_value=value,
                        proposer=candidate["created_by"],
                        approver=reviewed_by,
                        acknowledged=self_approval_acknowledged,
                        acknowledgement_reason=self_approval_reason,
                    )
            self_approval = verdict.get("audit") if verdict and verdict["allowed"] else None
            stored_reason = (
                self_approval_review_reason(self_approval, reason) if self_approval else reason
            )
            semantic = dict(
                decision_id=decision_id,
                action=action,
                new_state=new_state,
                reason=stored_reason,
                candidate_lineage_id=candidate_lineage_id,
                decision_value_digest=decision_value_digest,
            )
            request_hash = _request_hash(**semantic, policy_version=policy_version)
            legacy_hash = _request_hash(**semantic)

            # (1) Idempotency by (tenant, key) via request_hash: same key + same request ⇒ replay
            # the original authoritative result; same key + different request ⇒ conflict.
            existing = await conn.fetchrow(
                """
                SELECT *
                  FROM decision_reviews
                 WHERE tenant_id = $1::uuid AND idempotency_key = $2
                """,
                tenant_id,
                idempotency_key,
            )
            if existing is not None:
                if existing["request_hash"] == request_hash or (
                    # A review saved before the policy version entered the hash replays only
                    # under the policy version it recorded.
                    existing["request_hash"] == legacy_hash
                    and existing.get("policy_version") == policy_version
                ):
                    return _reviewed(existing, replay=True)
                return {"status": "conflict", "reason": "idempotency_key_payload_mismatch"}

            # (1b) The specialist refusal, then the separation-of-duties one (computed in step 0).
            if specialist_refusal is not None:
                return {
                    "status": "forbidden",
                    "reason": specialist_refusal.code,
                    "detail": specialist_refusal.detail(),
                }
            if verdict is not None and not verdict["allowed"]:
                return {
                    "status": "forbidden",
                    "reason": "separation_of_duties_violation",
                    "refusal": verdict["refusal"],
                    "message": verdict["message"],
                }

            # (1c) An automatic run (ADR-0060): read inside this transaction, whatever the
            # separation-of-duties switch says. It touches no other decision.
            if action == "approve":
                sealed = await conn.fetchrow(
                    "SELECT created_by, decision_value, to_jsonb(d) AS advice_source "
                    "FROM decision_record d "
                    "WHERE decision_id = $1 AND tenant_id = $2::uuid AND stage = 'candidate'",
                    decision_id,
                    tenant_id,
                )
                # A candidate committed after this statement would be seen by the update below:
                # approved without either check. What was not read here is not approved here.
                if sealed is None:
                    return {"status": "not_found"}
                if refused := _stored_advice_refusal(sealed["advice_source"], tenant_id=tenant_id):
                    return refused
                refusal = automatic_approval_refusal(
                    sealed["decision_value"],
                    creator=sealed["created_by"],
                    reviewer=reviewed_by,
                    signed=reviewer_signed,
                )
                if refusal:
                    return {"status": "forbidden", "reason": refusal}

            # (2) Atomic conditional transition on the dedicated review_state column. Evidence
            # (decision_value) untouched.
            updated = await conn.fetchrow(
                """
                UPDATE decision_record
                   SET review_state = $3, updated_at = now()
                 WHERE decision_id = $1
                   AND tenant_id = $2::uuid
                   AND stage = 'candidate'
                   AND review_state = 'pending_approval'
                   AND candidate_lineage_id = $4
                   AND ($3 = 'rejected' OR decision_value_digest = $5)
                RETURNING decision_id
                """,
                decision_id,
                tenant_id,
                new_state,
                candidate_lineage_id,
                decision_value_digest,
            )
            if updated is None:
                # Tenant-scoped classification (no cross-tenant oracle). Only candidates are
                # reviewable, so probe is scoped to stage='candidate' + tenant.
                probe = await conn.fetchrow(
                    """
                    SELECT review_state, candidate_lineage_id, decision_value_digest
                      FROM decision_record
                     WHERE decision_id = $1 AND tenant_id = $2::uuid AND stage = 'candidate'
                    """,
                    decision_id,
                    tenant_id,
                )
                if probe is None:
                    return {"status": "not_found"}
                if probe["review_state"] != "pending_approval":
                    return {"status": "conflict", "reason": "not_pending_approval"}
                if probe["candidate_lineage_id"] != candidate_lineage_id:
                    return {"status": "conflict", "reason": "candidate_lineage_mismatch"}
                # The reviewer approved a version the record does not carry (or a legacy row
                # without a server digest): fail closed — the candidate must be resubmitted.
                return {"status": "conflict", "reason": "decision_version_mismatch"}

            # (3) Append-only audit row. UNIQUE(tenant_id, decision_id) is the concurrency backstop.
            try:
                review_row = await conn.fetchrow(
                    """
                    INSERT INTO decision_reviews
                      (review_id, decision_id, tenant_id, action, previous_state, new_state,
                       reason, reviewed_by, candidate_lineage_id, idempotency_key, request_hash,
                       policy_version, approved_decision_value_digest)
                    VALUES ('rev_' || replace(gen_random_uuid()::text, '-', ''),
                            $1, $2::uuid, $3, 'pending_approval', $4, $5, $6, $7, $8, $9, $10,
                            $11)
                    RETURNING *
                    """,
                    decision_id,
                    tenant_id,
                    action,
                    new_state,
                    stored_reason,
                    reviewed_by,
                    candidate_lineage_id,
                    idempotency_key,
                    request_hash,
                    policy_version,
                    decision_value_digest,
                )
            except unique_violation:
                # A concurrent reviewer already recorded the terminal review for this decision.
                return {"status": "conflict", "reason": "already_reviewed"}

            # (4) Outbox event in the SAME transaction. No consumer is required for success.
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="DECISION_REVIEWED",
                aggregate_type="decision_record",
                aggregate_id=decision_id,
                payload={
                    "action": action,
                    "new_state": new_state,
                    "review_id": review_row["review_id"],
                    **({"self_approval": self_approval} if self_approval else {}),
                },
            )
            return _reviewed(review_row, replay=False)
    finally:
        await conn.close()


def _dispatch_policy_over(decision: Any, now: datetime) -> bool:
    """The approved dispatch policy of this decision has ended, or cannot be read. A decision
    without one has nothing that ends."""
    if not isinstance(decision, dict) or "dispatch_evidence" not in decision:
        return False
    refs = _dispatch_evidence(decision)
    return refs is None or _plan_expired(refs["valid_until"], now)


def _human_task_target(plan: Any, field_id: str) -> str | None:
    """A single explicit human target only. Never reinterpret a device as a task provider."""
    resources = _jsonish(plan.get("required_resources"))
    zones = _jsonish(plan.get("target_zone_ids"))
    if not isinstance(resources, list) or not field_id or (zones and field_id not in zones):
        return None
    targets = [
        r.get("target_id")
        for r in resources
        if isinstance(r, dict) and r.get("target_type") == "task" and not r.get("device_id")
    ]
    if len(targets) == 1 and isinstance(targets[0], str) and targets[0].strip() == targets[0]:
        return targets[0] or None
    return None


def _dispatch_evidence(value: Any) -> dict[str, str] | None:
    """References in the reviewed decision. Never substitute the review policy or client clock."""
    evidence = value.get("dispatch_evidence") if isinstance(value, dict) else None
    keys = ("policy_version", "weather_snapshot_id", "resource_snapshot_id", "valid_until")
    if not isinstance(evidence, dict) or not all(
        isinstance(evidence.get(k), str) and evidence[k].strip() for k in keys
    ):
        return None
    try:
        end = datetime.fromisoformat(evidence["valid_until"])
    except ValueError:
        return None
    if end.tzinfo is None:
        return None
    return {k: evidence[k] for k in keys}


async def list_review_queue(
    *,
    tenant_id: str,
    limit: int = 100,
    field_id: str | None = None,
    season_id: str | None = None,
) -> list[dict[str, Any]]:
    """Return authoritative pending decision candidates for a tenant.

    The dedicated ``review_state`` column is the only operational state source. Candidate
    evidence remains immutable inside ``decision_value`` and is returned for reviewer display.
    """
    if (field_id is None) != (season_id is None):
        raise ValueError("field_id and season_id are required together")
    conn = await _connect()
    try:
        if field_id is not None:
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
                # Explicit workflow read: approvals survive reload without treating JSON evidence
                # as operational state. A review/plan from another version never appears bound.
                rows = await conn.fetch(
                    """
                    SELECT d.decision_id, d.field_id, d.season_id, d.decision_type, d.region, d.stage,
                           d.decision_value, d.confidence, d.review_state, d.candidate_lineage_id,
                           d.decision_value_digest, d.created_at, d.updated_at,
                           to_jsonb(d)->>'correlation_id' AS correlation_id,
                           to_jsonb(r) AS saved_review, to_jsonb(p) AS saved_plan,
                           CASE WHEN a.dispatch_authorization_id IS NOT NULL THEN
                             jsonb_build_object(
                               'dispatch_authorization_id', a.dispatch_authorization_id,
                               'execution_plan_id', a.execution_plan_id,
                               'policy_version', a.policy_version,
                               'weather_snapshot_id', a.weather_snapshot_id,
                               'resource_snapshot_id', a.resource_snapshot_id,
                               'authorized_at', a.authorized_at, 'state', a.status,
                               'requests', COALESCE(history.requests, '[]'::jsonb)
                             )
                           END AS saved_authorization
                      FROM decision_record d
                      LEFT JOIN decision_reviews r
                        ON r.tenant_id=d.tenant_id AND r.decision_id=d.decision_id
                       AND r.candidate_lineage_id=d.candidate_lineage_id
                       AND r.new_state=d.review_state AND r.action='approve'
                       AND r.approved_decision_value_digest=d.decision_value_digest
                      LEFT JOIN LATERAL (
                        SELECT ep.* FROM decision_execution_plans ep
                         WHERE ep.tenant_id=d.tenant_id AND ep.decision_id=d.decision_id
                           AND ep.review_id=r.review_id
                           AND ep.candidate_lineage_id=d.candidate_lineage_id
                           AND ep.decision_value_digest=d.decision_value_digest
                         ORDER BY ep.created_at DESC, ep.execution_plan_id DESC LIMIT 1
                      ) p ON true
                      LEFT JOIN decision_dispatch_authorizations a
                        ON a.tenant_id=p.tenant_id AND a.execution_plan_id=p.execution_plan_id
                       AND a.decision_id=p.decision_id AND a.review_id=p.review_id
                       AND a.candidate_lineage_id=p.candidate_lineage_id
                       AND a.expected_plan_state=p.status AND a.status='authorized'
                      LEFT JOIN LATERAL (
                        -- Follow the persisted chain only. One sealed run can have multiple
                        -- openings. Never expose device payloads, keys or delivery credentials.
                        SELECT jsonb_agg(jsonb_build_object(
                          'execution_request_id', x.execution_request_id,
                          'dispatch_authorization_id', x.dispatch_authorization_id,
                          'request_state', x.status, 'run_opening', x.run_opening,
                          'target_type', x.target_type,
                          'delivery_attempt_id', t.delivery_attempt_id,
                          'receipt_id', CASE WHEN t.receipt_id=x.receipt_id AND
                            t.receipt_status=x.receipt_status AND x.receipt_status=x.status
                            THEN x.receipt_id END,
                          'verified_outcome_id', o.outcome_id,
                          'evidence_snapshot_id', o.evidence_snapshot_id,
                          'verification_state', o.verification_state,
                          'attributions', COALESCE((
                            SELECT jsonb_agg(jsonb_build_object(
                              'learning_attribution_id', l.learning_attribution_id, 'model_id', l.model_id)
                              ORDER BY l.attributed_at, l.learning_attribution_id)
                            FROM decision_learning_attributions l
                            WHERE l.tenant_id=o.tenant_id AND l.outcome_id=o.outcome_id
                              AND l.execution_request_id=x.execution_request_id
                              AND l.decision_id=d.decision_id AND l.field_id=d.field_id
                              AND l.season_id IS NOT DISTINCT FROM d.season_id
                              AND l.evidence_snapshot_id=o.evidence_snapshot_id
                              AND l.label=CASE WHEN o.success THEN 'success' ELSE 'failure' END
                              AND l.learning_state='attributed'
                          ), '[]'::jsonb)
                        ) ORDER BY x.requested_at, x.execution_request_id) AS requests
                        FROM decision_execution_requests x
                        LEFT JOIN decision_execution_delivery_attempts t
                          ON t.tenant_id=x.tenant_id AND t.execution_request_id=x.execution_request_id
                         AND t.adapter_kind=x.target_type
                        LEFT JOIN outcome_record o
                          ON o.tenant_id=x.tenant_id AND o.execution_request_id=x.execution_request_id
                         AND o.decision_id=x.decision_id AND o.execution_plan_id=x.execution_plan_id
                         AND o.dispatch_authorization_id=x.dispatch_authorization_id
                         AND (o.field_id IS NULL OR o.field_id=d.field_id)
                         AND o.receipt_id=x.receipt_id AND t.receipt_id=x.receipt_id
                         AND t.receipt_status=x.receipt_status AND x.receipt_status=x.status
                         AND x.status IN ('accepted','failed') AND o.verified_at IS NOT NULL
                         AND o.evidence_snapshot_id IS NOT NULL AND (
                           (o.verification_state='verified_failure' AND o.success IS FALSE) OR
                           (o.verification_state='verified_success' AND o.success IS TRUE
                             AND x.status='accepted' AND x.target_type='task'))
                        WHERE x.tenant_id=a.tenant_id AND x.execution_plan_id=a.execution_plan_id
                          AND x.decision_id=a.decision_id
                          AND x.dispatch_authorization_id=a.dispatch_authorization_id
                      ) history ON true
                     WHERE d.tenant_id=$1::uuid AND d.field_id=$3
                       AND COALESCE(d.season_id, d.decision_value->>'season_id')=$4
                       AND (d.season_id IS NULL OR d.decision_value->>'season_id' IS NULL
                            OR d.season_id=d.decision_value->>'season_id')
                       AND d.stage='candidate' AND d.decision_type='irrigation'
                       AND d.review_state IN ('pending_approval','approved')
                     ORDER BY d.created_at DESC, d.decision_id DESC LIMIT $2
                    """,
                    tenant_id,
                    max(1, min(int(limit), 200)),
                    field_id,
                    season_id,
                )
                items = []
                for row in rows:
                    item = dict(row)
                    # asyncpg's default JSONB codec returns strings. Publish objects to the UI,
                    # and never expose a malformed candidate as a usable workflow item.
                    value = item.get("decision_value")
                    if isinstance(value, str):
                        try:
                            value = json.loads(value)
                        except (TypeError, ValueError):
                            continue
                    if not isinstance(value, dict):
                        continue
                    item["decision_value"] = value
                    review = item.pop("saved_review")
                    plan = item.pop("saved_plan")
                    if isinstance(review, str):
                        review = json.loads(review)
                    if isinstance(plan, str):
                        plan = json.loads(plan)
                    item["review"] = _authoritative_review(review, replay=True) if review else None
                    if review:
                        item["review"].update(
                            new_state=review["new_state"],
                            approved_decision_value_digest=review["approved_decision_value_digest"],
                        )
                    # Preserve the manual-only projection. A different kind of plan must
                    # never become an input to the manual execution writer.
                    item["execution_plan"] = (
                        _authoritative_execution_plan(plan, replay=True)
                        if plan and plan["operation_type"] == "manual_irrigation"
                        else None
                    )
                    auth = item.pop("saved_authorization", None)
                    item["plan_history"] = None
                    if plan:
                        item["plan_history"] = {
                            "execution_plan_id": plan["execution_plan_id"],
                            "decision_id": plan["decision_id"],
                            "review_id": plan["review_id"],
                            "candidate_lineage_id": plan["candidate_lineage_id"],
                            "decision_value_digest": plan["decision_value_digest"],
                            "operation_type": plan["operation_type"],
                            "plan_state": plan["status"],
                            "plan_digest": plan["request_hash"],
                            "dispatch_evidence": _dispatch_evidence(value),
                            "task_target_id": _human_task_target(plan, item["field_id"]),
                            "planned_end": plan.get("planned_end"),
                            "expired": _plan_expired(plan.get("planned_end"), datetime.now(UTC)),
                            "authorization": json.loads(auth) if isinstance(auth, str) else auth,
                        }
                    items.append(item)
                return items
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            rows = await conn.fetch(
                """
                SELECT decision_id, field_id, decision_type, region, stage, decision_value,
                       confidence, review_state, candidate_lineage_id, decision_value_digest,
                       created_at, updated_at,
                       to_jsonb(decision_record)->>'correlation_id' AS correlation_id
                  FROM decision_record
                 WHERE tenant_id = $1::uuid
                   AND stage = 'candidate'
                   AND review_state = 'pending_approval'
                 ORDER BY created_at ASC, decision_id ASC
                 LIMIT $2
                """,
                tenant_id,
                max(1, min(int(limit), 200)),
            )
            return [dict(row) for row in rows]
    finally:
        await conn.close()


async def read_learning_inputs(*, tenant_id: str) -> dict[str, Any]:
    """Read only the inputs consumed by the dashboard, from one tenant snapshot."""
    conn = await _connect()
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            decisions = await conn.fetch(
                "SELECT tenant_id, field_id, region, created_at FROM decision_record "
                "WHERE tenant_id=$1::uuid",
                tenant_id,
            )
            outcomes = await conn.fetch(
                # Verified outcomes stored before 2026-12-29 name their field only through the decision.
                """SELECT o.outcome_id, o.tenant_id, COALESCE(o.field_id, d.field_id) AS field_id,
                          o.decision_id, COALESCE(o.region, d.region) AS region, o.success, o.created_at
                   FROM outcome_record o LEFT JOIN decision_record d
                     ON d.tenant_id=o.tenant_id AND d.decision_id=o.decision_id
                   WHERE o.tenant_id=$1::uuid""",
                tenant_id,
            )
            recommendations = await conn.fetch(
                """SELECT outcome_id, tenant_id, field_id, farm_id, season_id, crop,
                          recommendation_id, decision_id, predicted_yield_t_ha, actual_yield_t_ha,
                          accepted, matured_within_lag, issued_at, outcome_recorded_at
                   FROM recommendation_outcomes WHERE tenant_id=$1::uuid""",
                tenant_id,
            )
            links = await conn.fetch(
                """SELECT recommendation_id, min(decision_id) AS decision_id
                   FROM dispatch_decisions WHERE tenant_id=$1::uuid
                   GROUP BY recommendation_id HAVING count(DISTINCT decision_id)=1""",
                tenant_id,
            )
    finally:
        await conn.close()
    return {
        "decisions": [dict(row) for row in decisions],
        "outcomes": [dict(row) for row in outcomes],
        "recommendations": [dict(row) for row in recommendations],
        "dispatch_links": {row["recommendation_id"]: row["decision_id"] for row in links},
    }


async def field_evidence_counts(tenant_id: str, field_ids: list[str]) -> dict:
    """Return one count set for each requested field, including fields without evidence."""
    conn = await _connect()
    try:
        async with conn.transaction(readonly=True):
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            rows = await conn.fetch(
                """WITH targets AS (SELECT DISTINCT unnest($2::text[]) AS field_id),
                   decisions AS (
                     SELECT field_id, count(*) AS decisions FROM decision_record
                     WHERE tenant_id = $1::uuid AND field_id = ANY($2) GROUP BY field_id
                   ), owned AS ( -- two reads: a COALESCE over both would leave the field's index unused
                     SELECT field_id, success, created_at, metrics FROM outcome_record
                     WHERE tenant_id = $1::uuid AND field_id = ANY($2)
                     UNION ALL
                     SELECT d.field_id, o.success, o.created_at, o.metrics
                     FROM outcome_record o JOIN decision_record d
                       ON d.tenant_id = o.tenant_id AND d.decision_id = o.decision_id
                     WHERE o.tenant_id = $1::uuid AND o.field_id IS NULL AND d.field_id = ANY($2)
                   ), outcomes AS (
                     SELECT o.field_id, count(*) AS outcomes,
                            count(*) FILTER (WHERE o.success IS TRUE) AS successes,
                            max(o.created_at) AS last_outcome_at
                     FROM owned o
                     WHERE CASE WHEN o.metrics->>'n_evaluated' ~ '^[0-9]+([.][0-9]+)?$'
                                THEN (o.metrics->>'n_evaluated')::numeric ELSE 0 END > 0
                     GROUP BY 1
                   )
                   SELECT t.field_id, coalesce(d.decisions, 0) AS decisions,
                          coalesce(o.outcomes, 0) AS outcomes, coalesce(o.successes, 0) AS successes,
                          o.last_outcome_at
                   FROM targets t LEFT JOIN decisions d USING(field_id)
                                  LEFT JOIN outcomes o USING(field_id)""",
                tenant_id,
                field_ids,
            )
            return {
                row["field_id"]: {k: v for k, v in row.items() if k != "field_id"} for row in rows
            }
    finally:
        await conn.close()


async def list_dispatch_decisions(
    *, tenant_id: str, field_id: str | None, limit: int
) -> dict[str, Any]:
    """Read the same tenant-scoped dispatch ledger used by persist_dispatch_decision.

    A successful empty result means the query found no rows; mirror mode is refused by
    the route and storage failures propagate instead of becoming an empty history.
    """
    conn = await _connect()
    try:
        async with conn.transaction(readonly=True):
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            rows = await conn.fetch(
                """
                SELECT decision_id, tenant_id, recommendation_id, action_type, risk_level,
                       field_id, state, command, created_by, created_at, content_digest
                  FROM dispatch_decisions
                 WHERE tenant_id = $1::uuid
                   AND ($2::text IS NULL OR field_id = $2)
                 ORDER BY created_at DESC, decision_id DESC
                 LIMIT $3
                """,
                tenant_id,
                field_id,
                max(1, min(int(limit), 200)),
            )
            decisions = [{**dict(row), "command": _jsonish(row["command"])} for row in rows]
            return {"decisions": decisions, "count": len(decisions)}
    finally:
        await conn.close()


async def list_decision_records(
    *,
    tenant_id: str,
    field_id: str | None,
    decision_type: str | None,
    limit: int,
    outcome_id: str | None = None,
) -> dict[str, Any]:
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            rows = await conn.fetch(
                """
                SELECT decision_id, field_id, decision_type, region, stage, decision_value,
                       confidence, created_by, created_at,
                       to_jsonb(decision_record)->>'correlation_id' AS correlation_id
                  FROM decision_record
                 WHERE tenant_id = $1::uuid
                   AND ($2::text IS NULL OR field_id = $2)
                   AND ($3::text IS NULL OR decision_type = $3)
                   AND ($5::text IS NULL OR decision_id = (
                        SELECT decision_id FROM outcome_record
                         WHERE tenant_id = $1::uuid AND outcome_id = $5))
                 ORDER BY created_at DESC
                 LIMIT $4
                """,
                tenant_id,
                field_id,
                decision_type,
                limit,
                outcome_id,
            )
            decisions = [dict(row) for row in rows]
            return {"decisions": decisions, "count": len(decisions)}
    finally:
        await conn.close()


async def read_soil_execution_approval(*, tenant_id: str, decision_id: str) -> dict | None:
    """Return only the reviewed soil plan, from one owner-side snapshot."""
    conn = await _connect()
    try:
        async with conn.transaction(readonly=True):
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            row = await conn.fetchrow(
                """SELECT d.field_id, d.season_id, d.decision_value, d.decision_value_digest,
                          d.candidate_lineage_id, r.review_id, r.reviewed_by, r.reviewed_at
                     FROM decision_record d
                     JOIN decision_reviews r ON r.tenant_id=d.tenant_id
                      AND r.decision_id=d.decision_id
                      AND r.candidate_lineage_id=d.candidate_lineage_id
                      AND r.approved_decision_value_digest=d.decision_value_digest
                    WHERE d.tenant_id=$1::uuid AND d.decision_id=$2
                      AND d.decision_type='soil_execution'
                      AND d.stage='candidate' AND d.review_state='approved'
                      AND r.action='approve' AND r.new_state='approved'
                      AND r.previous_state='pending_approval'""",
                tenant_id,
                decision_id,
            )
    finally:
        await conn.close()
    if not row:
        return None
    value = _jsonish(row["decision_value"])
    if not isinstance(value, dict) or decision_value_digest(value) != row["decision_value_digest"]:
        return None
    plan = value.get("soil_execution")
    if not isinstance(plan, dict) or value.get("season_id") != row["season_id"]:
        return None
    if (
        not (row["candidate_lineage_id"] or "").strip()
        or value.get("candidate_lineage_id") != row["candidate_lineage_id"]
        or not isinstance(plan.get("planned"), dict)
        or not plan["planned"]
    ):
        return None
    try:
        valid_until = datetime.fromisoformat(plan["valid_until"])
        if not row["reviewed_at"] <= datetime.now(UTC) < valid_until:
            return None
    except (KeyError, TypeError, ValueError, OverflowError):
        return None
    if value.get("field_id") != row["field_id"] or value.get("tenant_id") != tenant_id:
        return None
    return {
        "authoritative": True,
        "tenant_id": tenant_id,
        "decision_id": decision_id,
        **{
            key: row[key]
            for key in (
                "field_id",
                "season_id",
                "review_id",
                "reviewed_by",
                "reviewed_at",
                "decision_value_digest",
            )
        },
        **{key: plan.get(key) for key in ("action_type", "profile_hash", "planned", "valid_until")},
    }


async def read_decision_lineage(
    *, tenant_id: str, limit: int, decision_id: str | None = None, field_id: str | None = None
) -> dict[str, Any]:
    """Read decision heads and their outcomes from one tenant-scoped database snapshot."""
    conn = await _connect()
    try:
        async with conn.transaction(isolation="repeatable_read", readonly=True):
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            heads = await conn.fetch(
                """SELECT decision_id, field_id, decision_type, region, stage, decision_value,
                          confidence, created_by, created_at, correlation_id
                   FROM decision_record WHERE tenant_id=$1::uuid
                     AND ($2::text IS NULL OR decision_id=$2)
                     AND ($3::text IS NULL OR field_id=$3)
                   ORDER BY created_at DESC, decision_id LIMIT $4""",
                tenant_id,
                decision_id,
                field_id,
                limit,
            )
            rows = await conn.fetch(
                """SELECT o.outcome_id, o.decision_id, o.field_id, o.region, 'outcome' AS stage,
                          o.planned, o.actual, o.metrics, o.success, o.created_by, o.created_at
                   FROM outcome_record o WHERE o.tenant_id=$1::uuid AND (
                     ($2::text IS NOT NULL AND o.decision_id=$2) OR
                     ($3::text IS NOT NULL AND (o.decision_id=ANY($4::text[]) OR
                       (o.field_id=$3 AND NOT EXISTS (SELECT 1 FROM decision_record d
                        WHERE d.tenant_id=o.tenant_id AND d.decision_id=o.decision_id)))))
                   ORDER BY o.created_at, o.outcome_id LIMIT $5""",
                tenant_id,
                decision_id,
                field_id,
                [h["decision_id"] for h in heads],
                limit if decision_id is not None else None,
            )
            decisions = [
                {**dict(r), "decision_value": _jsonish(r["decision_value"])} for r in heads
            ]
            outcomes = [
                {**dict(r), **{k: _jsonish(r[k]) for k in ("actual", "planned", "metrics")}}
                for r in rows
            ]
            if decision_id is not None:
                return {
                    "decision_id": decision_id,
                    "decision": decisions[0] if decisions else None,
                    "outcomes": outcomes,
                    "outcome_count": len(outcomes),
                    "stages_present": (["decision"] if decisions else [])
                    + (["outcome"] if outcomes else []),
                }
            grouped = {r["decision_id"]: [] for r in decisions}
            orphans = []
            for outcome in outcomes:
                grouped.get(outcome["decision_id"], orphans).append(outcome)
            return {
                "field_id": field_id,
                "decisions": [{**r, "outcomes": grouped[r["decision_id"]]} for r in decisions],
                "count": len(decisions),
                "orphan_outcomes": orphans,
            }
    finally:
        await conn.close()


# IRRIGATION-MANUAL-PLAN-NOT-BOUND-TO-DECISION-AMOUNT-01 — owner decision (2026-10-06): a manual
# irrigation plan binds to the approved decision's ``target_refill_mm`` within ±10%.
MANUAL_IRRIGATION_PLAN_TOLERANCE = 0.10


def _plausible_application_efficiency(efficiency: float) -> bool:
    """A fraction no lower than the platform's floor: 0.01 would plan 100 times the refill."""
    from shared.agronomy.numeric_validation import MIN_APPLICATION_EFFICIENCY

    return MIN_APPLICATION_EFFICIENCY <= efficiency <= 1


def _number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    try:
        number = float(value)
    except OverflowError:
        return None
    return number if math.isfinite(number) else None


def _manual_source_violation(
    value: dict[str, Any], field_id: str, tenant_id: str, payload: Any
) -> str | None:
    source = value.get("manual_execution_source")
    if (
        not isinstance(source, dict)
        or source.get("schema_version") != "manual-irrigation-source/v1"
    ):
        return "manual_irrigation_source_invalid"
    constraints = payload.constraints or {}
    required = (
        "schema_version",
        "field_id",
        "season_id",
        "system_id",
        "net_depth_mm",
        "target_depth_mm",
        "target_volume_m3",
        "application_efficiency",
        "irrigated_area_ha",
        "water_truth_digest",
        "specification_digest",
        "valid_from",
        "valid_until",
    )
    if any(key not in source or key not in constraints for key in required):
        return "manual_irrigation_source_incomplete"
    # Every constraint the browser supplies must be part of the immutable approved source.
    if any(key not in source or source[key] != val for key, val in constraints.items()):
        return "plan_constraints_differ_from_approved_source"
    if source["field_id"] != field_id or source["season_id"] != value.get("season_id"):
        return "manual_irrigation_source_scope_mismatch"
    if any(
        not isinstance(source[k], str) or not source[k].strip()
        for k in ("field_id", "season_id", "system_id")
    ):
        return "manual_irrigation_source_scope_missing"
    numeric = (
        "net_depth_mm",
        "target_depth_mm",
        "target_volume_m3",
        "application_efficiency",
        "irrigated_area_ha",
    )
    numbers = {key: _number(source[key]) for key in numeric}
    if any(number is None or number <= 0 for number in numbers.values()):
        return "manual_irrigation_source_amount_invalid"
    # JSON true == 1 in Python: separately reject booleans/non-numbers in the request.
    if any(_number(constraints[key]) is None for key in numeric):
        return "plan_constraints_differ_from_approved_source"
    net, gross, volume, efficiency, area = (numbers[key] for key in numeric)
    if not _plausible_application_efficiency(efficiency):
        return "manual_irrigation_source_efficiency_invalid"
    expected_net = _number(_mapping(value.get("recommendation")).get("target_refill_mm"))
    if expected_net is None or not math.isclose(net, expected_net, rel_tol=1e-9, abs_tol=1e-9):
        return "manual_irrigation_source_net_mismatch"
    if not math.isclose(gross, net / efficiency, rel_tol=1e-9, abs_tol=1e-9):
        return "manual_irrigation_source_gross_mismatch"
    if not math.isclose(volume, gross * area * 10, rel_tol=1e-9, abs_tol=1e-9):
        return "manual_irrigation_source_volume_mismatch"
    for key in ("water_truth_digest", "specification_digest"):
        digest = source[key]
        if (
            not isinstance(digest, str)
            or len(digest) != 64
            or any(c not in "0123456789abcdef" for c in digest)
        ):
            return "manual_irrigation_source_digest_invalid"
    specification = source.get("specification")
    water = source.get("water_truth")
    if not isinstance(specification, dict) or not isinstance(water, dict):
        return "manual_irrigation_source_evidence_missing"
    canonical = water.get("canonical")
    if not isinstance(canonical, dict):
        return "manual_irrigation_source_evidence_missing"
    for evidence in (specification, canonical):
        if (
            evidence.get("tenant_id") != tenant_id
            or evidence.get("field_id") != field_id
            or evidence.get("season_id") != source["season_id"]
        ):
            return "manual_irrigation_source_evidence_scope_mismatch"
    if (
        canonical.get("operational_eligible") is not True
        or water.get("applied_water_status") != "recorded"
    ):
        return "manual_irrigation_source_water_not_operational"
    if (
        specification.get("evidence_level") != "user_declared"
        or specification.get("system_id") != source["system_id"]
        or _number(specification.get("application_efficiency")) != efficiency
        or _number(specification.get("irrigated_area_ha")) != area
        or not isinstance(specification.get("source_reference"), str)
        or not specification["source_reference"].strip()
    ):
        return "manual_irrigation_source_specification_invalid"
    for evidence, key in ((specification, "specification_digest"), (water, "water_truth_digest")):
        try:
            digest = hashlib.sha256(
                json.dumps(
                    evidence,
                    sort_keys=True,
                    separators=(",", ":"),
                    ensure_ascii=False,
                    allow_nan=False,
                    default=str,
                ).encode()
            ).hexdigest()
        except (TypeError, ValueError):
            return "manual_irrigation_source_evidence_invalid"
        if digest != source[key]:
            return "manual_irrigation_source_evidence_digest_mismatch"
    try:
        start = datetime.fromisoformat(source["valid_from"].replace("Z", "+00:00"))
        end = datetime.fromisoformat(source["valid_until"].replace("Z", "+00:00"))
        if (
            start.utcoffset() is None
            or end.utcoffset() is None
            or end <= start
            or payload.planned_start != start
            or payload.planned_end != end
        ):
            return "plan_window_differs_from_approved_source"
        now = datetime.now(UTC)
        if end <= now:
            return "manual_irrigation_source_expired"
        water_until = datetime.fromisoformat(canonical["valid_until"].replace("Z", "+00:00"))
        observed = datetime.fromisoformat(specification["observed_at"].replace("Z", "+00:00"))
        if water_until.utcoffset() is None or end > water_until:
            return "manual_irrigation_source_water_validity_exceeded"
        if observed.utcoffset() is None or observed > now or observed > start:
            return "manual_irrigation_source_observation_invalid"
    except (AttributeError, KeyError, TypeError, ValueError):
        return "manual_irrigation_source_window_invalid"
    return None


MANUAL_IRRIGATION_OPERATION = "manual_irrigation"


def normalize_operation_type(value: Any) -> str:
    """One canonical spelling for an execution-plan ``operation_type`` (trimmed, lower-case).

    Every branch that keys on the operation (the manual-irrigation binding, the stored plan, its
    request hash and the execution-request match) must see the same value: a padded or
    case-variant spelling that skipped the manual-irrigation check here but still matched a
    trimming comparison downstream was a bypass (DECISION-MANUAL-PLAN-PADDED-OPERATION-BYPASS-01).
    """
    return str(value or "").strip().lower()


# ── Automatic run (ADR-0060): the sealed source, recomputed here with this service's own code ──
_AUTOMATIC_AMOUNTS = (
    "net_depth_mm",
    "application_efficiency",
    "irrigated_area_ha",
    "proven_flow_m3_h",
)
_AUTOMATIC_COUNTS = ("opening_count", "opening_duration_sec", "run_duration_sec")
_AUTOMATIC_RESULTS = (
    "target_depth_mm",
    "target_volume_m3",
    "planned_volume_m3",
    "volume_shortfall_m3",
)
# The evidence bodies: a plan may leave them out, because it carries what they prove.
_AUTOMATIC_EVIDENCE = ("flow_evidence", "soak_evidence", "water_truth")
_AUTOMATIC_REQUIRED = (
    "schema_version",
    "tenant_id",
    "field_id",
    "season_id",
    "efficiency_source",
    "area_source",
    "valve_id",
    "actuator_device_id",
    "soak_sec",
    "valid_from",
    "valid_until",
    "flow_evidence_digest",
    "soak_evidence_digest",
    "water_truth_digest",
    *_AUTOMATIC_AMOUNTS,
    *_AUTOMATIC_COUNTS,
    *_AUTOMATIC_RESULTS,
)


def _automatic_run_expected(
    net_mm: float, efficiency: float, area_ha: float, flow_m3_h: float, soak_sec: int | None
) -> dict[str, Any] | None:
    """The run these inputs allow, computed apart from the platform; None below one second.

    Whole seconds are cut down, never up, and shared equally between the fewest openings the
    device allows, so what is poured cannot exceed the approved volume.
    """
    net, eff, area, flow = (
        Fraction(Decimal(str(value))) for value in (net_mm, efficiency, area_ha, flow_m3_h)
    )
    seconds = (36000 * net * area) // (eff * flow)
    if seconds < 1:
        return None
    openings = -(-seconds // automatic_run.MAX_OPEN_DURATION_SEC)
    each = seconds // openings
    asked = 10 * net * area / eff
    poured = openings * each * flow / 3600
    return {
        "target_depth_mm": float(net / eff),
        "target_volume_m3": float(asked),
        "opening_count": openings,
        "opening_duration_sec": each,
        "run_duration_sec": openings * each + (openings - 1) * (soak_sec or 0),
        "planned_volume_m3": float(poured),
        "volume_shortfall_m3": float(asked - poured),
    }


# Letters to Unicode, blank to a reader (Hangul fillers).
_BLANK_LETTERS = "\u115f\u1160\u3164\uffa0"


def _aware_datetime(value: Any) -> datetime | None:
    try:
        moment = datetime.fromisoformat(value.replace("Z", "+00:00"))
    except (AttributeError, ValueError):
        return None
    return moment if moment.utcoffset() is not None else None


def _text(value: Any) -> str | None:
    """A name somebody can read: at least one visible letter or digit."""
    if not isinstance(value, str) or not any(
        char.isalnum() and char not in _BLANK_LETTERS for char in value
    ):
        return None
    return value.strip()


def _mapping(value: Any) -> dict[str, Any]:
    return value if isinstance(value, dict) else {}


def _stored_as_is(value: Any) -> bool:
    """Whether jsonb gives every number back as written: it has no -0.0, and 1e16 has no point."""
    if isinstance(value, dict):
        return all(map(_stored_as_is, value.values()))
    if isinstance(value, list):
        return all(map(_stored_as_is, value))
    if not isinstance(value, float) or not math.isfinite(value):  # not finite: refused elsewhere
        return True
    return repr(value) != "-0.0" and abs(value) < 1e16


def _evidence_digest(value: Any) -> str | None:
    try:
        blob = json.dumps(
            value,
            sort_keys=True,
            separators=(",", ":"),
            ensure_ascii=False,
            allow_nan=False,
            default=str,
        ).encode()
    except (TypeError, ValueError):  # a lone surrogate is a ValueError too
        return None
    return hashlib.sha256(blob).hexdigest()


def _storable(value: Any) -> bool:
    """PostgreSQL takes neither NaN nor a lone surrogate nor NUL in jsonb."""
    if isinstance(value, dict):
        return all(_storable(key) and _storable(item) for key, item in value.items())
    if isinstance(value, list):
        return all(map(_storable, value))
    if isinstance(value, float):
        return math.isfinite(value)
    return not isinstance(value, str) or not re.search("[\x00\ud800-\udfff]", value)


def _evidence_flow_m3_h(evidence: dict[str, Any]) -> Fraction | None:
    """Volume over time, by the rules of its kind: a metered run, or an approved valve test."""
    volume = _number(evidence.get("volume_m3"))
    if volume is None or volume <= 0:
        return None
    poured = Fraction(Decimal(str(volume)))
    if evidence.get("kind") == "metered_run":
        minutes = _number(evidence.get("runtime_minutes"))
        if evidence.get("volume_quality") != automatic_run.FLOW_VOLUME_QUALITY:
            return None
        if minutes is None or minutes < automatic_run.FLOW_RUN_MIN_MINUTES:
            return None
        if volume < automatic_run.FLOW_RUN_MIN_M3:
            return None
        return 60 * poured / Fraction(Decimal(str(minutes)))
    if evidence.get("kind") != "commissioning_test":
        return None
    seconds = evidence.get("duration_sec")
    recorder, approver = (_text(evidence.get(key)) for key in ("recorded_by", "approved_by"))
    shortest, longest = automatic_run.FLOW_TEST_SEC
    if (
        _text(evidence.get("test_id")) is None
        or recorder is None
        or approver is None
        or recorder.casefold() == approver.casefold()
        or type(seconds) is not int
        or not shortest <= seconds <= longest
    ):
        return None
    hourly = 3600 * poured / seconds
    lowest, highest = (Fraction(str(limit)) for limit in automatic_run.FLOW_TEST_M3_H)
    return hourly if lowest <= hourly <= highest else None


def _automatic_flow_violation(source: dict[str, Any], valid_until: datetime) -> str | None:
    """The flow must be what this very valve delivered, metered in a run or in an approved test."""
    evidence = source["flow_evidence"]
    if not isinstance(evidence, dict):
        return "automatic_irrigation_source_flow_unproven"
    measured_at = _aware_datetime(evidence.get("measured_at"))
    try:
        hourly = _evidence_flow_m3_h(evidence)
        proven = hourly is not None and float(hourly) == source["proven_flow_m3_h"]
    except OverflowError:
        proven = False
    if (
        not proven
        or evidence.get("field_id") != source["field_id"]
        or evidence.get("actuator_device_id") != source["actuator_device_id"]
        or measured_at is None
        or evidence.get("valve_id") != source["valve_id"]
        or measured_at > datetime.now(UTC)
    ):
        return "automatic_irrigation_source_flow_unproven"
    days = automatic_run.FLOW_EVIDENCE_MAX_AGE_DAYS[evidence["kind"]]
    if valid_until - measured_at > timedelta(days=days):
        return automatic_run.FLOW_EVIDENCE_STALE
    return None


def _automatic_soak_violation(source: dict[str, Any]) -> str | None:
    """Several openings carry the soak a named person set for this field; one opening, none."""
    soak, evidence = source["soak_sec"], source["soak_evidence"]
    set_at = _aware_datetime(_mapping(evidence).get("set_at"))
    if source["opening_count"] == 1:
        proven = soak is None and evidence is None
    else:
        proven = (
            type(soak) is int
            and 0 <= soak <= automatic_run.MAX_SOAK_SEC
            and isinstance(evidence, dict)
            and type(evidence.get("soak_sec")) is int
            and evidence["soak_sec"] == soak
            and evidence.get("field_id") == source["field_id"]
            and _text(evidence.get("record_id")) is not None
            and _text(evidence.get("set_by")) is not None
            and set_at is not None
            and set_at <= datetime.now(UTC)
        )
    return None if proven else "automatic_irrigation_source_soak_unproven"


def _another_plan_limit(value: dict[str, Any]) -> bool:
    """A plan limit named anywhere in the decision outside its source, however deep.

    The person signed the run's own numbers; ``max_irrigation_mm`` beside them is a second amount.
    """
    limits = {key for _reason, keys, _command in _PLAN_QUANTITY_LIMITS for key, _factor in keys}
    left: list[Any] = [{key: v for key, v in value.items() if key != automatic_run.SOURCE_KEY}]
    while left:
        part = left.pop()
        if isinstance(part, dict):
            if not limits.isdisjoint(part):
                return True
            left.extend(part.values())
        elif isinstance(part, list):
            left.extend(part)
    return False


def _unknown_automatic_key(source: dict[str, Any]) -> bool:
    """A key this service does not check, in the source or in the evidence it carries.

    Nothing may ride along: a reservation reads ``max_irrigation_mm`` from a plan's constraints.
    """
    water = source["water_truth"]
    bodies = [
        (source, {*_AUTOMATIC_REQUIRED, *_AUTOMATIC_EVIDENCE}),
        (water, {"applied_water_status", *automatic_run.WATER_TRUTH_KEYS}),
        *((water.get(name), keys) for name, keys in automatic_run.WATER_TRUTH_KEYS.items()),
    ]
    # Evidence that is no mapping, or of an unknown kind, is refused by the check of that evidence.
    kind = _text(_mapping(source["flow_evidence"]).get("kind"))
    if kind in automatic_run.FLOW_EVIDENCE_KEYS:
        bodies.append((source["flow_evidence"], automatic_run.FLOW_EVIDENCE_KEYS[kind]))
    if isinstance(source["soak_evidence"], dict):
        bodies.append((source["soak_evidence"], automatic_run.SOAK_EVIDENCE_KEYS))
    return any(not isinstance(body, dict) or not body.keys() <= known for body, known in bodies)


def _automatic_source_violation(value: dict[str, Any], field_id: Any, tenant_id: Any) -> str | None:
    """Why the sealed run does not hold up, whatever the clock says now — or None."""
    source = value[automatic_run.SOURCE_KEY]
    if not isinstance(source, dict) or source.get("schema_version") != automatic_run.SCHEMA_VERSION:
        return "automatic_irrigation_source_invalid"
    if _another_plan_limit(value):
        return "automatic_run_has_another_limit"
    if any(key not in source for key in (*_AUTOMATIC_REQUIRED, *_AUTOMATIC_EVIDENCE)):
        return "automatic_irrigation_source_incomplete"
    water = source["water_truth"]
    canonical = water.get("canonical") if isinstance(water, dict) else None
    if not isinstance(canonical, dict):
        return "automatic_irrigation_source_water_not_operational"
    if _unknown_automatic_key(source):
        return "automatic_irrigation_source_unknown_key"
    if not _stored_as_is(source):
        return "automatic_irrigation_source_number_unstable"
    if (
        _text(source["field_id"]) is None
        or _text(source["season_id"]) is None
        or value.get("season_id") != source["season_id"]
        or any(
            scope.get("tenant_id") != str(tenant_id)
            or scope.get("field_id") != field_id
            or scope.get("season_id") != source["season_id"]
            for scope in (source, canonical)
        )
    ):
        return "automatic_irrigation_source_scope_mismatch"
    if (
        canonical.get("operational_eligible") is not True
        or water.get("applied_water_status") != "recorded"
    ):
        return "automatic_irrigation_source_water_not_operational"
    if _text(source["valve_id"]) is None or _text(source["actuator_device_id"]) is None:
        return "automatic_irrigation_source_valve_missing"
    if (source["efficiency_source"], source["area_source"]) != (
        automatic_run.EFFICIENCY_SOURCE,
        automatic_run.AREA_SOURCE,
    ):
        return "automatic_irrigation_source_origin_unknown"
    amounts = [_number(source[key]) for key in _AUTOMATIC_AMOUNTS]
    if (
        any(amount is None or amount <= 0 for amount in amounts)
        or any(_number(source[key]) is None for key in _AUTOMATIC_RESULTS)
        or any(type(source[key]) is not int for key in _AUTOMATIC_COUNTS)
    ):
        return "automatic_irrigation_source_amount_invalid"
    net, efficiency = amounts[:2]
    if not _plausible_application_efficiency(efficiency):
        return "automatic_irrigation_source_efficiency_invalid"
    recommendation = _mapping(value.get("recommendation"))
    if (
        recommendation.get("should_irrigate") is not True
        or value.get("requires_expert_review")
        or recommendation.get("requires_expert_review")
    ):
        return "decision_does_not_recommend_irrigation"
    if _number(recommendation.get("target_refill_mm")) != net:
        return "automatic_irrigation_source_net_mismatch"
    advised = _mapping(recommendation.get("application"))
    if _number(advised.get("application_efficiency")) != efficiency:
        return "automatic_irrigation_source_efficiency_mismatch"
    start, end = _aware_datetime(source["valid_from"]), _aware_datetime(source["valid_until"])
    if start is None or end is None or end <= start:
        return "automatic_irrigation_source_window_invalid"
    if end - start > timedelta(seconds=automatic_run.MAX_WINDOW_SEC):
        return automatic_run.WINDOW_TOO_LONG
    water_until = _aware_datetime(canonical.get("valid_until"))
    if water_until is None or end > water_until:
        return "automatic_irrigation_source_water_validity_exceeded"
    if problem := _automatic_flow_violation(source, end) or _automatic_soak_violation(source):
        return problem
    try:
        expected = _automatic_run_expected(*amounts, source["soak_sec"])
    except OverflowError:
        return "automatic_irrigation_source_amount_invalid"
    if expected is None:
        return automatic_run.RUN_TOO_SHORT
    if any(source[key] != number for key, number in expected.items()):
        return "automatic_irrigation_source_amount_mismatch"
    if timedelta(seconds=expected["run_duration_sec"]) > end - start:
        return automatic_run.RUN_DOES_NOT_FIT_WINDOW
    for body in _AUTOMATIC_EVIDENCE:
        digest = _evidence_digest(source[body])
        if body == "soak_evidence" and source[body] is None:  # one opening: nothing to digest
            holds = source["soak_evidence_digest"] is None
        else:
            holds = digest is not None and digest == source[f"{body}_digest"]
        if not holds:
            return "automatic_irrigation_source_evidence_digest_mismatch"
    return None


def _decision_value(value: Any) -> dict[str, Any]:
    if isinstance(value, str):
        try:
            value = json.loads(value)
        except ValueError:
            return {}
    return value if isinstance(value, dict) else {}


def automatic_candidate_refusal(payload: Any, tenant_id: str) -> str | None:
    """Why a decision that carries an automatic source may not be stored. None without one."""
    value = _decision_value(payload.decision_value)
    if automatic_run.SOURCE_KEY not in value:
        return None
    if not automatic_run.automatic_runs_enabled():
        return automatic_run.DISABLED
    if payload.stage != "candidate":
        return "automatic_run_must_be_a_candidate"
    if payload.decision_type != "irrigation":
        return "automatic_run_requires_irrigation_decision"
    if "manual_execution_source" in value:
        return "automatic_run_and_manual_source_together"
    if problem := _automatic_source_violation(value, payload.field_id, tenant_id):
        return problem
    return None if _storable(value) else "automatic_irrigation_decision_unstorable"


def automatic_approval_refusal(
    decision_value: Any, *, creator: Any, reviewer: str, signed: bool
) -> str | None:
    """Why this reviewer may not approve a decision that carries an automatic source.

    Only a signed person who did not create it: not a policy actor, which holds no signed access
    token, and not the creator, whatever the separation-of-duties switch says. None without a
    source: every other decision keeps its own rules.
    """
    if automatic_run.SOURCE_KEY not in _decision_value(decision_value):
        return None
    if not automatic_run.automatic_runs_enabled():
        return automatic_run.DISABLED
    if signed is not True:
        return "automatic_run_needs_a_signed_person"
    if not str(creator or "").strip():
        return "automatic_run_creator_unknown"
    if same_actor(creator, reviewer):
        return "automatic_run_needs_another_approver"
    return None


def _same_json(first: Any, second: Any) -> bool:
    """Equal as JSON: ``true`` is not 1, while 4 and 4.0 are the same number."""
    if isinstance(first, bool) or isinstance(second, bool):
        return first is second
    if isinstance(first, dict) and isinstance(second, dict):
        return first.keys() == second.keys() and all(
            _same_json(item, second[key]) for key, item in first.items()
        )
    if isinstance(first, list) and isinstance(second, list):
        return len(first) == len(second) and all(map(_same_json, first, second))
    return first == second


def _automatic_irrigation_plan_violation(decision: Any, payload: Any) -> str | None:
    """Why a plan is not the automatic run a person approved — or None."""
    value = _decision_value(decision["decision_value"])
    if automatic_run.SOURCE_KEY not in value:
        return "automatic_irrigation_source_missing"
    if not automatic_run.automatic_runs_enabled():
        return automatic_run.DISABLED
    if normalize_operation_type(payload.operation_type) != automatic_run.OPERATION:
        return "automatic_run_needs_automatic_irrigation_plan"
    if decision["decision_type"] != "irrigation":
        return "automatic_run_requires_irrigation_decision"
    if problem := _automatic_source_violation(value, decision["field_id"], decision["tenant_id"]):
        return problem
    source = value[automatic_run.SOURCE_KEY]
    constraints = payload.constraints or {}
    if any(key not in constraints for key in _AUTOMATIC_REQUIRED):
        return "automatic_irrigation_source_incomplete"
    if any(
        key not in source or not _same_json(source[key], term) for key, term in constraints.items()
    ):
        return "plan_constraints_differ_from_approved_source"
    if payload.target_zone_ids:
        return "automatic_irrigation_zone_plan_refused"
    signed = {
        "device_id": source["actuator_device_id"],
        "target_id": source["actuator_device_id"],
        "valve_id": source["valve_id"],
    }
    resources = payload.required_resources or []
    named = resources[0] if len(resources) == 1 and isinstance(resources[0], dict) else {}
    if not {"device_id", "target_id"} & named.keys() or any(
        signed.get(key) != name for key, name in named.items()
    ):
        return "automatic_irrigation_plan_valve_mismatch"
    start, end = _aware_datetime(source["valid_from"]), _aware_datetime(source["valid_until"])
    if payload.planned_start != start or payload.planned_end != end:
        return "plan_window_differs_from_approved_source"
    now = datetime.now(UTC)
    if end <= now:
        return "automatic_irrigation_source_expired"
    if timedelta(seconds=source["run_duration_sec"]) > end - max(start, now):
        return automatic_run.RUN_DOES_NOT_FIT_WINDOW
    return None


def _manual_irrigation_plan_violation(decision: Any, payload: Any) -> str | None:
    """Why a manual-irrigation plan does not match the approved decision — or None."""
    if decision["decision_type"] != "irrigation":
        return "manual_irrigation_requires_irrigation_decision"
    if not decision["approved_decision_value_digest"]:
        return "decision_version_unbound"
    value = decision["decision_value"]
    if isinstance(value, str):
        value = json.loads(value)
    recommendation = _mapping(_mapping(value).get("recommendation"))
    if recommendation.get("should_irrigate") is not True:
        return "decision_does_not_recommend_irrigation"
    target = _number(recommendation.get("target_refill_mm"))
    if target is None or target <= 0:
        return "decision_has_no_refill_target"
    if "manual_execution_source" in value:
        return _manual_source_violation(
            value, decision["field_id"], str(decision["tenant_id"]), payload
        )
    # Pre-v1 decisions retain their historical amount-only contract. A present but invalid
    # v1 source never falls back to that legacy contract.
    constraints = payload.constraints or {}
    if constraints.get("field_id") != decision["field_id"]:
        return "plan_field_differs_from_decision"
    depth = _number(constraints.get("target_depth_mm"))
    refill = target
    if "application" in recommendation:
        # The refill is NET. The plan, the reservation, the meter and the ledger read this depth
        # as GROSS, so the plan states net / efficiency. A decision approved before it carried the
        # efficiency keeps the contract it was approved under.
        application = _mapping(recommendation["application"])
        efficiency = _number(application.get("application_efficiency"))
        if efficiency is None:
            return "decision_application_efficiency_unknown"
        if not _plausible_application_efficiency(efficiency):
            return "decision_application_efficiency_implausible"
        target = refill / efficiency
    if depth is None:
        return "plan_amount_diverges_from_decision"
    if abs(depth - target) <= MANUAL_IRRIGATION_PLAN_TOLERANCE * target:
        return None
    if abs(depth - refill) <= MANUAL_IRRIGATION_PLAN_TOLERANCE * refill:
        return "plan_depth_is_net_not_gross"
    return "plan_amount_diverges_from_decision"


def _plan_operation_violation(decision: Any, operation_type: Any, payload: Any) -> str | None:
    """Operation-specific binding of a plan to its approved decision — or None.

    Keyed on the canonical operation, never the raw spelling, so a padded or case-variant
    ``manual_irrigation`` cannot skip the manual-irrigation binding. A decision that carries an
    automatic source accepts that run's plan and no other, whatever operation the caller names.
    A plan to stop states no depth; what it may open is asked again when a command is requested.
    """
    from shared.actuation_killswitch import is_safe_direction

    row = dict(decision)
    value = _decision_value(row.get("decision_value"))
    if (
        normalize_operation_type(operation_type) == automatic_run.OPERATION
        or automatic_run.SOURCE_KEY in value
    ):
        if violation := _automatic_irrigation_plan_violation(decision, payload):
            return violation
    elif normalize_operation_type(operation_type) == MANUAL_IRRIGATION_OPERATION:
        if violation := _manual_irrigation_plan_violation(decision, payload):
            return violation
    if "task_source" in value and not is_safe_direction(operation_type):
        task = value["task_source"]
        refs = _dispatch_evidence(value)
        if (
            not isinstance(task, dict)
            or not task.get("target_id")
            or not refs
            or normalize_operation_type(operation_type) != "irrigation"
            or payload.required_resources
            != [{"target_type": "task", "target_id": task["target_id"]}]
            or payload.target_zone_ids
            or payload.constraints
            or payload.safety_conditions
            or payload.weather_window_reference
            or payload.planned_start
            or payload.planned_end != _aware_datetime(refs["valid_until"])
            or _plan_expired(payload.planned_end, datetime.now(UTC))
        ):
            return "task_source_mismatch"
    if not is_safe_direction(operation_type) and ledger_versions.rests_on_ledger_row(
        decision_id=row.get("decision_id"),
        decision_type=row.get("decision_type"),
        decision_value=value,
    ):
        return ledger_versions.plan_depth_refusal(
            value.get(ledger_versions.KEY), getattr(payload, "constraints", None)
        )
    return None


def _execution_plan_request_hash(
    *,
    decision_id: str,
    review_id: str,
    candidate_lineage_id: str,
    payload: Any,
    decision_value_digest: str | None = None,
) -> str:
    blob = json.dumps(
        {
            "decision_id": decision_id,
            "review_id": review_id,
            "candidate_lineage_id": candidate_lineage_id,
            "decision_value_digest": decision_value_digest,
            "operation_type": normalize_operation_type(payload.operation_type),
            "planned_start": str(payload.planned_start) if payload.planned_start else None,
            "planned_end": str(payload.planned_end) if payload.planned_end else None,
            "target_zone_ids": payload.target_zone_ids,
            "required_resources": payload.required_resources,
            "constraints": payload.constraints,
            "safety_conditions": payload.safety_conditions,
            "weather_window_reference": payload.weather_window_reference,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def _authoritative_execution_plan(row: Any, *, replay: bool) -> dict[str, Any]:
    created_at = row["created_at"]
    result = {
        "status": "ok",
        "replay": replay,
        "authoritative": True,
        "persisted": True,
        "correlation_id": str(row["correlation_id"]) if row.get("correlation_id") else None,
        "execution_plan_id": row["execution_plan_id"],
        "decision_id": row["decision_id"],
        "review_id": row["review_id"],
        "candidate_lineage_id": row["candidate_lineage_id"],
        "plan_state": row["status"],
        "created_by": row["created_by"],
        "created_at": created_at.isoformat() if hasattr(created_at, "isoformat") else created_at,
        "plan_digest": row["request_hash"],
        "decision_value_digest": row["decision_value_digest"],
    }
    if row.get("operation_type") == "manual_irrigation":
        # Read back the owner's stored values, not the incoming plan request.
        result["tenant_id"] = str(row["tenant_id"])
        result["manual_plan_source"] = {
            "operation_type": row["operation_type"],
            "planned_start": _iso(row["planned_start"]),
            "planned_end": _iso(row["planned_end"]),
            "constraints": _jsonish(row["constraints"]),
            "safety_conditions": _jsonish(row["safety_conditions"]),
            "weather_window_reference": _jsonish(row["weather_window_reference"]),
        }
    return result


async def create_execution_plan(
    *,
    tenant_id: str,
    decision_id: str,
    review_id: str,
    candidate_lineage_id: str,
    idempotency_key: str,
    created_by: str,
    payload: Any,
) -> dict[str, Any]:
    """WX-10.9: persist one planned execution plan for an approved decision.

    The decision and terminal review are checked in the same transaction. No decision evidence
    is mutated and no dispatch/task/equipment side effect is emitted. Same-key/same-payload is a
    deterministic replay; same-key/different-payload conflicts.
    """
    operation_type = normalize_operation_type(payload.operation_type)
    if not operation_type:
        return {"status": "invalid", "reason": "operation_type_required"}
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            source = await conn.fetchrow(
                """
                SELECT d.decision_id, d.tenant_id, d.review_state, d.candidate_lineage_id, d.field_id,
                       d.decision_type, d.decision_value, d.decision_value_digest,
                       r.review_id, r.new_state, r.approved_decision_value_digest,
                       to_jsonb(d) AS advice_source
                  FROM decision_record d
                  JOIN decision_reviews r
                    ON r.tenant_id=d.tenant_id AND r.decision_id=d.decision_id
                 WHERE d.tenant_id=$1::uuid AND d.decision_id=$2
                """,
                tenant_id,
                decision_id,
            )
            # The plan digest commits to the approved VERSION, so a replay is only a replay of a
            # plan for the same version (035).
            bound_digest = source["decision_value_digest"] if source else None
            request_hash = _execution_plan_request_hash(
                decision_id=decision_id,
                review_id=review_id,
                candidate_lineage_id=candidate_lineage_id,
                payload=payload,
                decision_value_digest=bound_digest,
            )
            prior = await conn.fetchrow(
                """
                SELECT * FROM decision_execution_plans
                 WHERE tenant_id=$1::uuid AND idempotency_key=$2
                """,
                tenant_id,
                idempotency_key,
            )
            if prior:
                if prior["request_hash"] != request_hash:
                    return {"status": "conflict", "reason": "idempotency_key_payload_mismatch"}
                return _authoritative_execution_plan(prior, replay=True)

            if not source:
                return {"status": "not_found"}
            if source["review_state"] != "approved" or source["new_state"] != "approved":
                return {"status": "conflict", "reason": "decision_not_approved"}
            if source["candidate_lineage_id"] != candidate_lineage_id:
                return {"status": "conflict", "reason": "candidate_lineage_mismatch"}
            if source["review_id"] != review_id:
                return {"status": "conflict", "reason": "review_id_mismatch"}
            # Fail closed on a NULL approved digest (a pre-035 approval bound no version): a plan
            # may only derive from an approval of the exact version the record carries.
            approved = source["approved_decision_value_digest"]
            if not approved:
                return {"status": "conflict", "reason": "decision_version_unbound"}
            if approved != source["decision_value_digest"]:
                return {"status": "conflict", "reason": "decision_version_mismatch"}
            if refused := _stored_advice_refusal(
                source["advice_source"], tenant_id=tenant_id, plan_operation=operation_type
            ):
                return refused
            violation = _plan_operation_violation(source, operation_type, payload)
            if violation:
                return {"status": "conflict", "reason": violation}

            plan_id = (
                "xplan_"
                + hashlib.sha256(
                    f"{tenant_id}:{decision_id}:{idempotency_key}".encode()
                ).hexdigest()[:20]
            )
            row = await conn.fetchrow(
                """
                INSERT INTO decision_execution_plans
                  (execution_plan_id, tenant_id, decision_id, review_id,
                   candidate_lineage_id, operation_type, planned_start, planned_end,
                   target_zone_ids, required_resources, constraints, safety_conditions,
                   weather_window_reference, status, idempotency_key, request_hash, created_by,
                   decision_value_digest)
                VALUES ($1,$2::uuid,$3,$4,$5,$6,$7,$8,$9::jsonb,$10::jsonb,$11::jsonb,
                        $12::jsonb,$13::jsonb,'planned',$14,$15,$16,$17)
                ON CONFLICT DO NOTHING
                RETURNING *
                """,
                plan_id,
                tenant_id,
                decision_id,
                review_id,
                candidate_lineage_id,
                operation_type,
                payload.planned_start,
                payload.planned_end,
                json.dumps(payload.target_zone_ids, ensure_ascii=False),
                json.dumps(payload.required_resources, ensure_ascii=False, default=str),
                json.dumps(payload.constraints, ensure_ascii=False, default=str),
                json.dumps(payload.safety_conditions, ensure_ascii=False, default=str),
                json.dumps(payload.weather_window_reference, ensure_ascii=False, default=str)
                if payload.weather_window_reference is not None
                else None,
                idempotency_key,
                request_hash,
                created_by,
                bound_digest,
            )
            if row is None:
                # A competing request won a unique constraint. Re-read deterministically; no
                # endpoint retry and no transaction-aborting exception path.
                concurrent = await conn.fetchrow(
                    """SELECT * FROM decision_execution_plans
                         WHERE tenant_id=$1::uuid AND (decision_id=$2 OR idempotency_key=$3)""",
                    tenant_id,
                    decision_id,
                    idempotency_key,
                )
                if (
                    concurrent
                    and concurrent["idempotency_key"] == idempotency_key
                    and concurrent["request_hash"] == request_hash
                ):
                    return _authoritative_execution_plan(concurrent, replay=True)
                return {"status": "conflict", "reason": "execution_plan_already_exists"}

            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="EXECUTION_PLAN_CREATED",
                aggregate_type="decision_execution_plans",
                aggregate_id=row["execution_plan_id"],
                payload={
                    "decision_id": decision_id,
                    "review_id": review_id,
                    "status": "planned",
                },
            )
            return _authoritative_execution_plan(row, replay=False)
    finally:
        await conn.close()


async def get_execution_plan_state(*, tenant_id: str, execution_plan_id: str) -> dict[str, Any]:
    """IRRIGATION-MANUAL-EXECUTION-NOT-RECHECKED-AT-ACTION-01 — the live state a manual execution
    re-checks at start and at confirm: the plan's digest and window, the version it was derived
    from, and the decision's CURRENT version and review state. Read-only and tenant-scoped; the
    caller (platform) fails closed on any mismatch. ``bound`` is the server's own verdict.

    It also returns what the plan approved (field, season, zones, targets, constraints) and what was
    dispatched under it (authorization, execution request). These live only in this service's
    database, and the platform needs them to settle an automatic run after its valve receipts
    arrive (ADR-0049 wiring): by then the request is terminal and in no queue feed."""
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            row = await conn.fetchrow(
                """
                SELECT p.execution_plan_id, p.decision_id, p.request_hash, p.status,
                       p.planned_start, p.planned_end, p.operation_type,
                       p.decision_value_digest AS plan_decision_value_digest,
                       p.target_zone_ids, p.required_resources, p.constraints,
                       d.review_state, d.decision_value_digest AS current_decision_value_digest,
                       d.field_id, d.created_at AS decided_at,
                       COALESCE(d.season_id, d.decision_value->>'season_id') AS season_id,
                       d.decision_value->$4 AS automatic_source,
                       d.decision_value->$5 AS ledger_version, d.decision_type, d.decision_value,
                       to_jsonb(d) AS advice_source,
                       a.dispatch_authorization_id, a.authorized_at,
                       x.execution_request_id, x.target_type, x.target_id, x.command_payload,
                       x.status AS request_state, x.receipt_status, x.receipt_payload,
                       extract(epoch FROM now() - x.received_at)::float8 AS receipt_age_s
                  FROM decision_execution_plans p
                  JOIN decision_record d
                    ON d.tenant_id = p.tenant_id AND d.decision_id = p.decision_id
                  LEFT JOIN decision_dispatch_authorizations a
                    ON a.tenant_id = p.tenant_id AND a.execution_plan_id = p.execution_plan_id
                  LEFT JOIN LATERAL (
                       SELECT q.* FROM decision_execution_requests q
                        WHERE q.tenant_id = a.tenant_id
                          AND q.dispatch_authorization_id = a.dispatch_authorization_id
                          -- Of a sealed run: its first opening. A CLOSE under it is not the
                          -- dispatch; naming it here would say that the run had been opened.
                          AND (lower(btrim(p.operation_type)) <> $3 OR q.run_opening IS NOT NULL)
                        ORDER BY q.run_opening NULLS FIRST LIMIT 1) x ON true
                 WHERE p.tenant_id = $1::uuid AND p.execution_plan_id = $2
                """,
                tenant_id,
                execution_plan_id,
                automatic_run.OPERATION,
                automatic_run.SOURCE_KEY,
                ledger_versions.KEY,
            )
            run = (
                await _automatic_run_state(
                    conn,
                    tenant_id=tenant_id,
                    dispatch_authorization_id=row["dispatch_authorization_id"],
                )
                if row is not None and row["dispatch_authorization_id"]
                else None
            )
            newer = (
                await _newer_irrigation_decision(
                    conn, tenant_id=tenant_id, decision_id=row["decision_id"]
                )
                if run is not None
                else None
            )
            ledger_day = (
                await _ledger_day(conn, tenant_id=tenant_id, decision_id=row["decision_id"])
                if row is not None and _rests_on_ledger_row(row)
                else None
            )
    finally:
        await conn.close()
    if row is None:
        return {"status": "not_found"}

    def _iso(v: Any) -> Any:
        return v.isoformat() if hasattr(v, "isoformat") else v

    # What the adapter said about the request, and how long ago on this database's clock: a refused
    # command leaves no other trace, and the platform returns the water it held only on this proof.
    receipt = _request_receipt(row)
    plan_digest = row["plan_decision_value_digest"]
    sealed = _jsonish(row["automatic_source"])
    bound = (
        row["review_state"] == "approved"
        and plan_digest is not None
        and plan_digest == row["current_decision_value_digest"]
    )
    return {
        "status": "ok",
        "authoritative": True,
        "execution_plan_id": row["execution_plan_id"],
        "decision_id": row["decision_id"],
        "plan_digest": row["request_hash"],
        "plan_state": row["status"],
        "operation_type": row["operation_type"],
        "planned_start": _iso(row["planned_start"]),
        "planned_end": _iso(row["planned_end"]),
        "review_state": row["review_state"],
        "decision_value_digest": plan_digest,
        "current_decision_value_digest": row["current_decision_value_digest"],
        "bound": bound,
        # Whether the advice the decision cites, if any, may still be acted on (ADR-0055).
        "advice_check": _plan_advice_check(
            row["advice_source"], tenant_id=tenant_id, plan_operation=row["operation_type"]
        ),
        "field_id": row["field_id"],
        "decided_at": _iso(row["decided_at"]),
        "season_id": row["season_id"],
        "target_zone_ids": _jsonish(row["target_zone_ids"]) or [],
        "required_resources": _jsonish(row["required_resources"]) or [],
        "constraints": _jsonish(row["constraints"]) or {},
        "dispatch_authorization_id": row["dispatch_authorization_id"],
        "authorized_at": _iso(row["authorized_at"]),
        "execution_request": (
            {
                "execution_request_id": row["execution_request_id"],
                "target_type": row["target_type"],
                "target_id": row["target_id"],
                "command_payload": _jsonish(row["command_payload"]) or {},
                "state": row["request_state"],
                "receipt": receipt,
            }
            if row["execution_request_id"]
            else None
        ),
        # What a sealed run rests on, for the platform to compare with its records before each opening.
        "automatic_run_source": (
            {key: sealed.get(key) for key in automatic_run.RECHECKED_KEYS}
            if isinstance(sealed, dict)
            else None
        ),
        # The ledger row a deficit proposal was read from; the platform compares it with the row.
        ledger_versions.KEY: _jsonish(row["ledger_version"]),
        # What the other proposals of that ledger day came to; None for a decision of another kind.
        ledger_versions.DAY_KEY: ledger_day,
        # The openings of a sealed run that was started (ADR-0060); None for every other plan.
        "automatic_run": run,
        # Of a started run only: the approved irrigation decision that has replaced this one.
        "newer_decision_id": newer,
    }


def _request_receipt(row: Any) -> dict[str, Any] | None:
    said = _jsonish(row["receipt_payload"])
    said = said if isinstance(said, dict) else {}
    if not row["receipt_status"]:
        return None
    return {
        "status": row["receipt_status"],
        "reason": said.get("reason") or said.get("device_validation"),
        "nothing_sent": said.get("nothing_sent") is True,
        "age_s": row["receipt_age_s"],
    }


def _dispatch_authorization_request_hash(
    *,
    execution_plan_id: str,
    decision_id: str,
    review_id: str,
    candidate_lineage_id: str,
    payload: Any,
) -> str:
    blob = json.dumps(
        {
            "execution_plan_id": execution_plan_id,
            "decision_id": decision_id,
            "review_id": review_id,
            "candidate_lineage_id": candidate_lineage_id,
            "expected_plan_state": payload.expected_plan_state,
            **(
                {"expected_plan_digest": payload.expected_plan_digest}
                if getattr(payload, "expected_plan_digest", None)
                else {}
            ),
            "policy_version": payload.policy_version,
            "weather_snapshot_id": payload.weather_snapshot_id,
            "resource_snapshot_id": payload.resource_snapshot_id,
            "authorization_reason": payload.authorization_reason,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def _authoritative_dispatch_authorization(row: Any, *, replay: bool) -> dict[str, Any]:
    authorized_at = row["authorized_at"]
    return {
        "status": "ok",
        "replay": replay,
        "authoritative": True,
        "persisted": True,
        "correlation_id": str(row["correlation_id"]) if row.get("correlation_id") else None,
        "dispatch_authorization_id": row["dispatch_authorization_id"],
        "execution_plan_id": row["execution_plan_id"],
        "decision_id": row["decision_id"],
        "review_id": row["review_id"],
        "candidate_lineage_id": row["candidate_lineage_id"],
        "authorization_state": row["status"],
        "policy_version": row["policy_version"],
        "weather_snapshot_id": row["weather_snapshot_id"],
        "resource_snapshot_id": row["resource_snapshot_id"],
        "authorized_by": row["authorized_by"],
        "authorized_at": authorized_at.isoformat()
        if hasattr(authorized_at, "isoformat")
        else authorized_at,
    }


async def authorize_dispatch(
    *,
    tenant_id: str,
    execution_plan_id: str,
    decision_id: str,
    review_id: str,
    candidate_lineage_id: str,
    idempotency_key: str,
    authorized_by: str,
    payload: Any,
) -> dict[str, Any]:
    """WX-10.10: persist one authorization for a still-valid planned execution plan.

    The plan, terminal review, and decision approval are verified in one transaction. The
    function emits only an authorization-created outbox record; it never dispatches, creates a
    task, or issues an equipment command.
    """
    request_hash = _dispatch_authorization_request_hash(
        execution_plan_id=execution_plan_id,
        decision_id=decision_id,
        review_id=review_id,
        candidate_lineage_id=candidate_lineage_id,
        payload=payload,
    )
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            prior = await conn.fetchrow(
                """
                SELECT * FROM decision_dispatch_authorizations
                 WHERE tenant_id=$1::uuid AND idempotency_key=$2
                """,
                tenant_id,
                idempotency_key,
            )

            source = await conn.fetchrow(
                """
                SELECT p.execution_plan_id, p.decision_id, p.review_id,
                       p.candidate_lineage_id, p.status AS plan_state, p.planned_end,
                       p.operation_type AS plan_operation_type,
                       p.request_hash AS plan_digest, p.required_resources, p.target_zone_ids,
                       p.decision_value_digest AS plan_version, d.decision_value_digest AS current_version,
                       r.approved_decision_value_digest AS reviewed_version,
                       d.candidate_lineage_id AS current_lineage, r.candidate_lineage_id AS reviewed_lineage,
                       r.review_id AS saved_review_id, r.action AS review_action,
                       r.policy_version AS review_policy,
                       d.review_state, r.new_state, r.reviewed_by,
                       to_jsonb(d) AS advice_source
                  FROM decision_execution_plans p
                  JOIN decision_record d
                    ON d.tenant_id=p.tenant_id AND d.decision_id=p.decision_id
                  JOIN decision_reviews r
                    ON r.tenant_id=p.tenant_id AND r.decision_id=p.decision_id
                   AND r.review_id=p.review_id
                 WHERE p.tenant_id=$1::uuid AND p.execution_plan_id=$2
                 FOR UPDATE OF p, d
                """,
                tenant_id,
                execution_plan_id,
            )
            if not source:
                return {"status": "not_found"}
            # Do not grant against an unrelated review or a different version of the evidence.
            # A legacy chain has three null digests. Never mix a legacy row with a bound version.
            if not (
                source["saved_review_id"] == source["review_id"]
                and source["current_lineage"]
                == source["reviewed_lineage"]
                == source["candidate_lineage_id"]
                and source["current_version"]
                == source["reviewed_version"]
                == source["plan_version"]
            ):
                return {"status": "conflict", "reason": "dispatch_evidence_mismatch"}
            expected = getattr(payload, "expected_plan_digest", None)
            decision = _jsonish(source["advice_source"])["decision_value"]
            # A reviewed dispatch policy is distinct from the reviewer's policy.
            # Never replace its weather or resource references with caller-supplied ones.
            if isinstance(decision, dict) and (
                "dispatch_evidence" in decision or "task_source" in decision
            ):
                refs = _dispatch_evidence(decision)
                if not source["current_version"] or expected != source["plan_digest"]:
                    return {"status": "conflict", "reason": "dispatch_plan_changed"}
                if not refs or any(
                    getattr(payload, key) != refs[key]
                    for key in ("weather_snapshot_id", "resource_snapshot_id", "policy_version")
                ):
                    return {"status": "conflict", "reason": "dispatch_snapshot_mismatch"}
                if not prior and _plan_expired(refs["valid_until"], datetime.now(UTC)):
                    return {"status": "conflict", "reason": "dispatch_policy_expired"}
            elif expected is not None:
                # The review queue also covers plans with no dispatch policy.
                # Bind these to their exact approved revision and review policy.
                if (
                    not source["current_version"]
                    or expected != source["plan_digest"]
                    or payload.policy_version != source["review_policy"]
                ):
                    return {"status": "conflict", "reason": "plan_revision_mismatch"}
            if expected is not None and not (payload.authorization_reason or "").strip():
                return {"status": "conflict", "reason": "authorization_reason_required"}
            if prior and prior["request_hash"] != request_hash:
                return {"status": "conflict", "reason": "idempotency_key_payload_mismatch"}
            if source["plan_state"] != "planned" or payload.expected_plan_state != "planned":
                return {"status": "conflict", "reason": "execution_plan_not_planned"}
            if (
                source["review_state"] != "approved"
                or source["new_state"] != "approved"
                or source["review_action"] != "approve"
            ):
                return {"status": "conflict", "reason": "decision_not_approved"}
            if source["decision_id"] != decision_id:
                return {"status": "conflict", "reason": "decision_id_mismatch"}
            if source["review_id"] != review_id:
                return {"status": "conflict", "reason": "review_id_mismatch"}
            if source["candidate_lineage_id"] != candidate_lineage_id:
                return {"status": "conflict", "reason": "candidate_lineage_mismatch"}
            # An answer that was lost is given again to the same person. It grants nothing new:
            # what opens water is asked for its advice, its field and its time when it is
            # requested, and for its advice and time again when it is claimed. The authorization
            # may be needed for a stop.
            if prior:
                if prior["authorized_by"] != authorized_by:
                    return {"status": "conflict", "reason": "idempotency_key_actor_mismatch"}
                return _authoritative_dispatch_authorization(prior, replay=True)
            if _plan_expired(source.get("planned_end"), datetime.now(UTC)):
                return {"status": "conflict", "reason": "plan_expired"}
            # Whether the field is still the one the advice was about is not asked here. A plan
            # called an irrigation may be authorized in order to stop, and nobody knows it yet.
            if refused := _stored_advice_refusal(
                source["advice_source"],
                tenant_id=tenant_id,
                plan_operation=source["plan_operation_type"],
            ):
                return refused
            from shared.actuation_killswitch import is_safe_direction

            if not is_safe_direction(source["plan_operation_type"]) and isinstance(decision, dict):
                stored = _jsonish(source["advice_source"])
                target = _human_task_target(source, stored.get("field_id"))
                if "task_source" in decision:
                    from live_claim import verify_task

                    task = decision["task_source"]
                    if (
                        not isinstance(task, dict)
                        or not target
                        or task.get("target_id") != target
                        or source["plan_operation_type"] != "irrigation"
                    ):
                        return {"status": "conflict", "reason": "task_source_mismatch"}
                    reason = await verify_task(
                        tenant_id,
                        stored,
                        {
                            "reviewed_by": source["reviewed_by"],
                            "authorized_by": authorized_by,
                            "stage": "authorize",
                            "specialty": "irrigation",
                            "request_id": execution_plan_id,
                        },
                    )
                    if reason:
                        return {"status": "conflict", "reason": reason}
                    if _plan_expired(source["planned_end"], datetime.now(UTC)):
                        return {"status": "conflict", "reason": "plan_expired"}
                elif (
                    target
                    and _production_environment()
                    and source["plan_operation_type"] == "irrigation"
                ):
                    return {"status": "conflict", "reason": "task_source_missing"}
            # Separation of duties: the reviewer who approved the decision may not authorize it.
            if separation_of_duties_violation(source.get("reviewed_by"), authorized_by) or (
                expected is not None and same_actor(source.get("reviewed_by"), authorized_by)
            ):
                return {"status": "forbidden", "reason": "separation_of_duties_violation"}

            authorization_id = (
                "dauth_"
                + hashlib.sha256(
                    f"{tenant_id}:{execution_plan_id}:{idempotency_key}".encode()
                ).hexdigest()[:20]
            )
            row = await conn.fetchrow(
                """
                INSERT INTO decision_dispatch_authorizations
                  (dispatch_authorization_id, tenant_id, execution_plan_id, decision_id,
                   review_id, candidate_lineage_id, expected_plan_state, policy_version,
                   weather_snapshot_id, resource_snapshot_id, authorization_reason, status,
                   idempotency_key, request_hash, authorized_by)
                VALUES ($1,$2::uuid,$3,$4,$5,$6,'planned',$7,$8,$9,$10,'authorized',$11,$12,$13)
                ON CONFLICT DO NOTHING
                RETURNING *
                """,
                authorization_id,
                tenant_id,
                execution_plan_id,
                decision_id,
                review_id,
                candidate_lineage_id,
                payload.policy_version,
                payload.weather_snapshot_id,
                payload.resource_snapshot_id,
                payload.authorization_reason,
                idempotency_key,
                request_hash,
                authorized_by,
            )
            if row is None:
                concurrent = await conn.fetchrow(
                    """SELECT * FROM decision_dispatch_authorizations
                         WHERE tenant_id=$1::uuid
                           AND (execution_plan_id=$2 OR idempotency_key=$3)""",
                    tenant_id,
                    execution_plan_id,
                    idempotency_key,
                )
                if (
                    concurrent
                    and concurrent["idempotency_key"] == idempotency_key
                    and concurrent["request_hash"] == request_hash
                ):
                    if concurrent["authorized_by"] != authorized_by:
                        return {"status": "conflict", "reason": "idempotency_key_actor_mismatch"}
                    return _authoritative_dispatch_authorization(concurrent, replay=True)
                return {"status": "conflict", "reason": "dispatch_authorization_already_exists"}

            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="DISPATCH_AUTHORIZATION_CREATED",
                aggregate_type="decision_dispatch_authorizations",
                aggregate_id=row["dispatch_authorization_id"],
                payload={
                    "execution_plan_id": execution_plan_id,
                    "decision_id": decision_id,
                    "status": "authorized",
                },
            )
            return _authoritative_dispatch_authorization(row, replay=False)
    finally:
        await conn.close()


def _request_operation_type(payload: Any) -> str:
    """The execution request's operation as stored, hashed and published: trimmed only.

    ``_execution_request_plan_violation`` accepts a request only when this value equals the plan's
    canonical operation, so every accepted request is stored canonical. Case is not loosened.
    """
    return str(payload.operation_type or "").strip()


def _execution_request_hash(*, dispatch_authorization_id: str, payload: Any) -> str:
    blob = json.dumps(
        {
            "dispatch_authorization_id": dispatch_authorization_id,
            "execution_plan_id": payload.execution_plan_id,
            "decision_id": payload.decision_id,
            "target_type": payload.target_type,
            "target_id": payload.target_id,
            # Hashed as stored: trimmed (the plan match already requires the trimmed value to equal
            # the canonical plan operation), so a retry that differs only in padding replays.
            "operation_type": _request_operation_type(payload),
            "command_payload": payload.command_payload,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def _authoritative_execution_request(row: Any, *, replay: bool) -> dict[str, Any]:
    requested_at = row["requested_at"]
    return {
        "status": "ok",
        "replay": replay,
        "authoritative": True,
        "persisted": True,
        "correlation_id": str(row["correlation_id"]) if row.get("correlation_id") else None,
        "execution_request_id": row["execution_request_id"],
        "dispatch_authorization_id": row["dispatch_authorization_id"],
        "execution_plan_id": row["execution_plan_id"],
        "decision_id": row["decision_id"],
        "target_type": row["target_type"],
        "target_id": row["target_id"],
        "operation_type": row["operation_type"],
        "execution_state": row["status"],
        "requested_by": row["requested_by"],
        "requested_at": requested_at.isoformat()
        if hasattr(requested_at, "isoformat")
        else requested_at,
    }


# --- IRR-F01 Gate B-delivery: thin reservation dispatch-intent inbox --------------------
# Records DELIVERY of a reservation dispatch INTENT from the platform outbox (a durable,
# deduplicated receipt) WITHOUT creating an execution_request. Fulfillment (turning a received
# intent into an authorized execution_request) is a later, explicit WX-10-gated step.

RESERVATION_INBOX_CONSUMER = "reservation_dispatch_inbox"

_RESERVATION_EVENT_STATE = {
    "irrigation.reservation.dispatch_requested": "received",
    "irrigation.reservation.dispatch_failed": "failure_notice",
}


def _reservation_intent_hash(*, source_event_id: str, event_type: str, payload: Any) -> str:
    blob = json.dumps(
        {
            "source_event_id": source_event_id,
            "event_type": event_type,
            "evaluation_id": getattr(payload, "evaluation_id", None),
            "reservation_ids": list(getattr(payload, "reservation_ids", []) or []),
            "execution_ref_type": getattr(payload, "execution_ref_type", None),
            "execution_ref_id": getattr(payload, "execution_ref_id", None),
            "raw_payload": getattr(payload, "raw_payload", {}) or {},
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def _reservation_replay_matches(row: Any, request_hash: str, payload: Any) -> bool:
    # Keep historical request hashes and receipt IDs stable; bind the stored envelope too.
    return (
        row["request_hash"] == request_hash
        and row["correlation_id"] == getattr(payload, "correlation_id", None)
        and row["causation_id"] == getattr(payload, "causation_id", None)
    )


def _authoritative_inbox(row: Any, *, replay: bool) -> dict[str, Any]:
    received_at = row["received_at"]
    return {
        "authoritative": True,
        "persisted": True,
        "replay": replay,
        "inbox_id": row["inbox_id"],
        "receipt_id": row["receipt_id"],
        "source_event_id": row["source_event_id"],
        "event_type": row["event_type"],
        "dispatch_state": row["dispatch_state"],
        "evaluation_id": row["evaluation_id"],
        "execution_ref_type": row["execution_ref_type"],
        "execution_ref_id": row["execution_ref_id"],
        "received_at": received_at.isoformat()
        if hasattr(received_at, "isoformat")
        else received_at,
    }


async def _touch_consumer_heartbeat(conn: Any, consumer_name: str, event_id: str) -> None:
    await conn.execute(
        """INSERT INTO decision_consumer_heartbeats
             (consumer_name, last_seen_at, last_event_id, processed_count)
           VALUES ($1, now(), $2, 1)
           ON CONFLICT (consumer_name) DO UPDATE
             SET last_seen_at = now(),
                 last_event_id = EXCLUDED.last_event_id,
                 processed_count = decision_consumer_heartbeats.processed_count + 1""",
        consumer_name,
        event_id,
    )


async def record_reservation_dispatch_intent(
    *, tenant_id: str, source_event_id: str, event_type: str, payload: Any
) -> dict[str, Any]:
    """Idempotently record a delivered reservation dispatch intent. Never creates an
    execution_request. Returns status: received | failure_notice (first delivery),
    duplicate (idempotent redelivery, same receipt), or conflict (same event id, different
    payload — a corrupted/forged redelivery)."""
    state = _RESERVATION_EVENT_STATE.get(event_type)
    if state is None:
        return {"status": "conflict", "reason": "unsupported_event_type"}
    request_hash = _reservation_intent_hash(
        source_event_id=source_event_id, event_type=event_type, payload=payload
    )
    conn = await _connect()
    try:
        async with conn.transaction():
            # 037 forces tenant RLS on the inbox: bind before the first read so the
            # policy (not only the WHERE clause) scopes every statement below.
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            prior = await conn.fetchrow(
                "SELECT * FROM decision_reservation_dispatch_inbox "
                "WHERE tenant_id=$1::uuid AND source_event_id=$2",
                tenant_id,
                source_event_id,
            )
            if prior:
                if not _reservation_replay_matches(prior, request_hash, payload):
                    return {"status": "conflict", "reason": "source_event_payload_mismatch"}
                return {"status": "duplicate", **_authoritative_inbox(prior, replay=True)}
            inbox_id = (
                "rdi_" + hashlib.sha256(f"{tenant_id}:{source_event_id}".encode()).hexdigest()[:20]
            )
            receipt_id = (
                "rcpt_"
                + hashlib.sha256(
                    f"{tenant_id}:{source_event_id}:{request_hash}".encode()
                ).hexdigest()[:20]
            )
            row = await conn.fetchrow(
                """INSERT INTO decision_reservation_dispatch_inbox
                     (inbox_id,tenant_id,source_event_id,event_type,evaluation_id,reservation_ids,
                      execution_ref_type,execution_ref_id,correlation_id,causation_id,payload,
                      dispatch_state,receipt_id,request_hash)
                   VALUES ($1,$2::uuid,$3,$4,$5,$6::jsonb,$7,$8,$9,$10,$11::jsonb,$12,$13,$14)
                   ON CONFLICT (tenant_id, source_event_id) DO NOTHING RETURNING *""",
                inbox_id,
                tenant_id,
                source_event_id,
                event_type,
                getattr(payload, "evaluation_id", None),
                _json(list(getattr(payload, "reservation_ids", []) or [])),
                getattr(payload, "execution_ref_type", None),
                getattr(payload, "execution_ref_id", None),
                getattr(payload, "correlation_id", None),
                getattr(payload, "causation_id", None),
                _json(getattr(payload, "raw_payload", {}) or {}),
                state,
                receipt_id,
                request_hash,
            )
            if row is None:
                # Concurrent delivery won the unique index — re-read and return its receipt.
                row = await conn.fetchrow(
                    "SELECT * FROM decision_reservation_dispatch_inbox "
                    "WHERE tenant_id=$1::uuid AND source_event_id=$2",
                    tenant_id,
                    source_event_id,
                )
                if row is None:
                    return {"status": "conflict", "reason": "source_event_readback_unverified"}
                if not _reservation_replay_matches(row, request_hash, payload):
                    return {"status": "conflict", "reason": "source_event_payload_mismatch"}
                return {"status": "duplicate", **_authoritative_inbox(row, replay=True)}
            await _touch_consumer_heartbeat(conn, RESERVATION_INBOX_CONSUMER, source_event_id)
            return {"status": state, **_authoritative_inbox(row, replay=False)}
    finally:
        await conn.close()


# ── Execution request ⇄ approved plan binding (P0: the request carried client-chosen fields) ──
# A request used to copy target/operation/command from the caller after checking only ids and
# states, so an approved "irrigate zone A for 20 min" plan could authorize "open valve B for
# 30 min". These pure helpers bind the request to what the plan actually approved.
EXECUTION_REQUEST_MAX_AGE_DEFAULT_S = 3600.0
# (conflict reason, plan constraint keys with factor to base unit, command keys with factor).
_PLAN_QUANTITY_LIMITS: tuple[
    tuple[str, tuple[tuple[str, float], ...], tuple[tuple[str, float], ...]], ...
] = (
    (
        "duration_exceeds_plan",
        (("max_duration_sec", 1.0), ("max_duration_seconds", 1.0), ("max_duration_minutes", 60.0)),
        (
            ("duration_sec", 1.0),
            ("duration_seconds", 1.0),
            ("duration_min", 60.0),
            ("duration_minutes", 60.0),
            ("minutes", 60.0),
        ),
    ),
    (
        "quantity_exceeds_plan",
        (("max_irrigation_mm", 1.0), ("max_amount_mm", 1.0)),
        (("amount_mm", 1.0), ("irrigation_mm", 1.0)),
    ),
)


def _as_utc(value: Any) -> datetime | None:
    """timestamptz/ISO text ⇒ aware UTC datetime; anything unreadable ⇒ None."""
    if isinstance(value, str):
        try:
            value = datetime.fromisoformat(value.strip().replace("Z", "+00:00"))
        except ValueError:
            return None
    if not isinstance(value, datetime):
        return None
    if value.tzinfo is None:
        return value.replace(tzinfo=UTC)
    return value.astimezone(UTC)


def _plan_expired(planned_end: Any, now: datetime) -> bool:
    """True when the plan's approved window has closed. An unreadable bound fails closed."""
    if planned_end is None:
        return False
    end = _as_utc(planned_end)
    return end is None or now > end


# A plan approved for a window must not fire before it opens; allow only clock skew between the
# planner's clock and this database.
PLAN_START_SKEW_S = 60.0


def _plan_not_started(planned_start: Any, now: datetime) -> bool:
    """True before the plan's approved window opens (minus skew). An unreadable bound fails closed."""
    if planned_start is None:
        return False
    start = _as_utc(planned_start)
    return start is None or (start - now).total_seconds() > PLAN_START_SKEW_S


def _opens_water(layers: list[dict[str, Any]]) -> bool:
    """Unless every command named in either layer is a safe-direction close/stop, it may open."""
    from shared.actuation_killswitch import opens_water

    return opens_water(layers)


def _acts(target_type: str, layers: list[dict[str, Any]]) -> bool:
    """Everything but a device's CLOSE, which must never wait for the state of some advice or of
    the ledger. A person reads a task whole: a command named close says nothing of its rest."""
    from shared.actuation_killswitch import acts

    return acts(target_type, layers)


def _tells_to_open(target_type: Any, layers: list[dict[str, Any]]) -> bool:
    from shared.actuation_killswitch import tells_to_open

    return tells_to_open(target_type, layers)


def _sends_a_person_to_stop(plan: Any, target_type: str, layers: list[dict[str, Any]]) -> bool:
    """``plan``: a row that holds the plan's ``plan_operation_type`` and ``target_zone_ids``."""
    from shared.actuation_killswitch import sends_a_person_to_stop

    zones = _jsonish(plan["target_zone_ids"])
    return sends_a_person_to_stop(plan["plan_operation_type"], zones, target_type, layers)


def _opens_under_a_closing_plan(
    plan_operation: str, target_type: str, layers: list[dict[str, Any]]
) -> bool:
    """An approved stop covers no opening: not a device's, nor one a person is told to do.

    A task that names no command ("go and stop the irrigation") opens nothing.
    """
    from shared.actuation_killswitch import is_safe_direction

    return is_safe_direction(plan_operation) and _tells_to_open(target_type, layers)


def _execution_request_max_age_s() -> float:
    raw = os.getenv("DECISION_EXECUTION_REQUEST_MAX_AGE_S", "").strip()
    try:
        value = float(raw) if raw else EXECUTION_REQUEST_MAX_AGE_DEFAULT_S
    except ValueError:
        return EXECUTION_REQUEST_MAX_AGE_DEFAULT_S
    if not math.isfinite(value) or value <= 0:
        return EXECUTION_REQUEST_MAX_AGE_DEFAULT_S
    return value


def _command_layers(command_payload: Any) -> list[dict[str, Any]]:
    """The command envelope and its nested ``payload`` — the two places the adapter reads."""
    from shared.actuation_killswitch import command_layers

    return command_layers(_jsonish(command_payload))


def _layer_values(layers: list[dict[str, Any]], keys: tuple[str, ...]) -> list[Any]:
    return [layer[k] for layer in layers for k in keys if layer.get(k) not in (None, "")]


def _non_negative_number(value: Any) -> float | None:
    if isinstance(value, bool) or not isinstance(value, int | float):
        return None
    number = float(value)
    return number if math.isfinite(number) and number >= 0 else None


# The actuator reads one duration field, ``duration_sec``, and converts nothing. Other spellings on
# an equipment request are refused here, synchronously, instead of failing later in the receipt:
# alone they would leave an OPEN without a duration; beside ``duration_sec`` they must agree.
# (key, factor to seconds). Conversion from minutes belongs to the producer, not to this check.
_NON_CANONICAL_DURATION_KEYS: tuple[tuple[str, float], ...] = (
    ("duration_seconds", 1.0),
    ("duration_min", 60.0),
    ("duration_mins", 60.0),
    ("duration_minutes", 60.0),
    ("durationMinutes", 60.0),
    ("minutes", 60.0),
)


def _equipment_duration_violation(layers: list[dict[str, Any]]) -> str | None:
    """Pure: ``non_canonical_duration_field`` / ``conflicting_duration_fields`` / ``None``."""
    others = [
        (raw, factor)
        for key, factor in _NON_CANONICAL_DURATION_KEYS
        for raw in _layer_values(layers, (key,))
    ]
    if not others:
        return None
    canonical = _layer_values(layers, ("duration_sec",))
    if not canonical:
        return "non_canonical_duration_field"
    seconds: list[float] = []
    for raw, factor in [(v, 1.0) for v in canonical] + others:
        number = _non_negative_number(raw)
        if number is None:
            return "conflicting_duration_fields"
        seconds.append(number * factor)
    if max(seconds) - min(seconds) > 1e-6:
        return "conflicting_duration_fields"
    return None


def _equipment_open_duration_violation(layers: list[dict[str, Any]]) -> str | None:
    """Pure (ACTUATOR-OPEN-WITHOUT-DURATION-01, ADR-0048): an opening request needs a bounded duration.

    The actuator reads ``duration_sec`` from the nested ``payload`` only (``_parse_dispatch_command``)
    and refuses an OPEN without a positive whole number of seconds within the firmware ceiling.
    Refusing here keeps such a request from ever being queued or claimed. A close needs none.
    """
    from shared.actuation_duration import open_duration_refusal

    if not _opens_water(layers):
        return None
    inner = layers[1] if len(layers) > 1 else {}
    duration = inner.get("duration_sec")
    refusal = open_duration_refusal(duration)
    if refusal:
        return refusal
    outer = layers[0].get("duration_sec") if layers else None
    if outer is not None and (isinstance(outer, bool) or outer != duration):
        return "conflicting_duration_fields"
    return None


def _execution_request_plan_violation(plan: Any, payload: Any, *, now: datetime) -> str | None:
    """Pure check: is this request covered by the approved plan? ``None`` or a conflict reason.

    Every value the adapter could act on is checked in both the command envelope and its nested
    ``payload``, so a permitted value in one layer cannot mask a different one in the other.
    """
    if _plan_expired(plan.get("planned_end"), now):
        return "plan_expired"
    # The plan side is canonicalised (legacy rows may be padded/case-variant); the request must
    # name that canonical operation — case is not loosened here, only surrounding whitespace.
    plan_operation = normalize_operation_type(plan.get("plan_operation_type"))
    if _request_operation_type(payload) != plan_operation:
        return "operation_type_mismatch"

    layers = _command_layers(payload.command_payload)
    if _opens_under_a_closing_plan(plan_operation, payload.target_type, layers):
        return "closing_plan_opens_nothing"
    # ADR-0060: a sealed run is several openings with soaks. A command opens the valve in its name
    # only as one numbered opening of it, exactly as long as was signed; a close stays free.
    if problem := _automatic_opening_violation(plan, plan_operation, payload, layers):
        return problem
    # N4: the actuator records the claimed request's plan id; a command naming another plan's id
    # in either layer is refused rather than recorded beside it.
    command_plans = {str(v).strip() for v in _layer_values(layers, ("execution_plan_id",))}
    if command_plans and command_plans != {
        str(getattr(payload, "execution_plan_id", "") or "").strip()
    }:
        return "command_plan_mismatch"
    target_id = str(payload.target_id or "").strip()
    # The adapter looks the device up by the id as it is written: a padded one is no device there,
    # and the request would be refused for good after it had been accepted here.
    named = [payload.target_id, *_layer_values(layers, ("device_id", "device"))]
    if payload.target_type == "equipment" and any(
        isinstance(name, str) and name != name.strip() for name in named
    ):
        return "device_id_not_canonical"
    resources = _jsonish(plan.get("required_resources")) or []
    plan_targets = {
        str(r.get(k)).strip()
        for r in (resources if isinstance(resources, list) else [])
        if isinstance(r, dict)
        for k in ("target_id", "device_id")
        if r.get(k) not in (None, "")
    }
    zones_raw = _jsonish(plan.get("target_zone_ids")) or []
    plan_zones = {str(z).strip() for z in (zones_raw if isinstance(zones_raw, list) else []) if z}
    # Equipment moves water: a plan that names neither a target nor a zone approved nothing.
    if payload.target_type != "task" and not plan_targets and not plan_zones:
        return "plan_target_unbound"
    if plan_targets and target_id not in plan_targets:
        return "target_mismatch"
    command_devices = {str(v).strip() for v in _layer_values(layers, ("device_id", "device"))}
    if command_devices and command_devices != {target_id}:
        return "command_target_mismatch"
    if plan_zones:
        zones = {str(v).strip() for v in _layer_values(layers, ("zone_id", "field_id"))}
        if not zones or not zones <= plan_zones:
            return "target_zone_mismatch"

    if payload.target_type == "equipment":
        field_ids = {str(v).strip() for v in _layer_values(layers, ("field_id",))}
        decision_field = plan.get("decision_field_id")
        if decision_field and field_ids != {str(decision_field)}:
            return "command_field_mismatch"
        if not decision_field and field_ids and not field_ids <= plan_zones:
            return "command_field_unbound"
        # The actuator scopes its field kill switch by this field: an opening command that names
        # no field under a decision with none could only be halted by tenant or valve scope.
        if not decision_field and not field_ids and _opens_water(layers):
            return "command_field_unbound"
        command_decisions = {str(v) for v in _layer_values(layers, ("decision_id",))}
        if command_decisions and command_decisions != {str(plan["decision_id"])}:
            return "command_decision_mismatch"
        duration_violation = _equipment_duration_violation(layers)
        if duration_violation:
            return duration_violation
        open_violation = _equipment_open_duration_violation(layers)
        if open_violation:
            return open_violation

    constraints = _jsonish(plan.get("constraints")) or {}
    if not isinstance(constraints, dict):
        constraints = {}
    for reason, limit_keys, command_keys in _PLAN_QUANTITY_LIMITS:
        requested: list[float] = []
        for key, factor in command_keys:
            for raw in _layer_values(layers, (key,)):
                number = _non_negative_number(raw)
                if number is None:
                    return "invalid_command_quantity"
                requested.append(number * factor)
        if not requested:
            continue
        for key, factor in limit_keys:
            if key not in constraints:
                continue
            limit = _non_negative_number(constraints[key])
            if limit is None:
                return "plan_quantity_unreadable"
            if max(requested) > limit * factor:
                return reason
        if reason == "duration_exceeds_plan" and plan.get("planned_end") is not None:
            end = _as_utc(plan.get("planned_end"))
            if end is None or (end - now).total_seconds() < max(requested):
                return "duration_exceeds_plan_window"
    return None


def _automatic_opening_violation(
    plan: Any, plan_operation: str, payload: Any, layers: list[dict[str, Any]]
) -> str | None:
    """What one command may say about the opening it is, from the command and the plan alone."""
    named = [
        layer[automatic_run.OPENING_KEY] for layer in layers if automatic_run.OPENING_KEY in layer
    ]
    if plan_operation != automatic_run.OPERATION or not _opens_water(layers):
        return "run_opening_needs_an_automatic_run" if named else None
    if not automatic_run.automatic_runner_enabled():
        return automatic_run.NO_RUNNER
    if payload.target_type != "equipment":
        return "automatic_run_opens_equipment_only"
    inner = layers[1] if len(layers) > 1 else {}
    signed = _mapping(_jsonish(plan.get("constraints")))
    number, count = inner.get(automatic_run.OPENING_KEY), signed.get("opening_count")
    if type(number) is not int or type(count) is not int or not 1 <= number <= count:
        return "automatic_run_opening_unknown"
    if any(type(name) is not int or name != number for name in named):
        return "automatic_run_opening_unknown"
    duration = inner.get("duration_sec")
    if type(duration) is not int or duration != signed.get("opening_duration_sec"):
        return "automatic_run_opening_duration_mismatch"
    return None


async def _automatic_run_state(
    conn: Any, *, tenant_id: str, dispatch_authorization_id: str
) -> dict[str, Any] | None:
    """A started run and every opening asked for, with this database's clock; None: not started."""
    run = await conn.fetchrow(
        """SELECT *, extract(epoch FROM now() - started_at)::float8 AS age_s
             FROM decision_automatic_irrigation_runs
            WHERE tenant_id=$1::uuid AND dispatch_authorization_id=$2""",
        tenant_id,
        dispatch_authorization_id,
    )
    if run is None:
        return None
    openings = await conn.fetch(
        """SELECT r.execution_request_id, r.run_opening, r.target_type, r.target_id,
                  r.command_payload, r.status, r.receipt_status, r.receipt_payload, r.requested_at,
                  a.claimed_at, extract(epoch FROM now() - a.claimed_at)::float8 AS claim_age_s,
                  extract(epoch FROM now() - r.received_at)::float8 AS receipt_age_s
             FROM decision_execution_requests r
             LEFT JOIN decision_execution_delivery_attempts a
               ON a.tenant_id=r.tenant_id AND a.execution_request_id=r.execution_request_id
            WHERE r.tenant_id=$1::uuid AND r.dispatch_authorization_id=$2
              AND r.run_opening IS NOT NULL
            ORDER BY r.run_opening""",
        tenant_id,
        dispatch_authorization_id,
    )
    return {
        **{
            key: run[key]
            for key in (
                "dispatch_authorization_id",
                "execution_plan_id",
                "decision_id",
                "field_id",
                "actuator_device_id",
                "opening_count",
                "opening_duration_sec",
                "soak_sec",
                "started_by",
                "end_reason",
                "ended_by",
                "age_s",
            )
        },
        "started_at": _iso(run["started_at"]),
        "ended_at": _iso(run["ended_at"]),
        "openings": [
            {
                "run_opening": opening["run_opening"],
                "execution_request_id": opening["execution_request_id"],
                "target_type": opening["target_type"],
                "target_id": opening["target_id"],
                "command_payload": _jsonish(opening["command_payload"]) or {},
                "state": opening["status"],
                "requested_at": _iso(opening["requested_at"]),
                "claimed_at": _iso(opening["claimed_at"]),
                "claim_age_s": opening["claim_age_s"],
                "receipt": _request_receipt(opening),
            }
            for opening in openings
        ],
    }


# Another irrigation decision for the same field that was approved after this one ($2), by a person or
# by the policy that approves in one's place (WATER_DEFICIT_AUTO_EXECUTION_ENABLED, off). When
# the approval was given is what counts, not when the proposal was written; a proposal nobody has
# approved, or one that was refused, is not a decision.
_NEWER_DECISION_SQL = """
SELECT o.decision_id
  FROM decision_record d
  JOIN decision_record o
    ON o.tenant_id=d.tenant_id AND o.field_id=d.field_id AND o.decision_id<>d.decision_id
   AND o.decision_type LIKE 'irrigation%' AND o.review_state='approved'
  JOIN decision_reviews n
    ON n.tenant_id=o.tenant_id AND n.decision_id=o.decision_id AND n.action='approve'
 WHERE d.tenant_id=$1::uuid AND d.decision_id=$2
   AND n.reviewed_at > COALESCE((SELECT max(m.reviewed_at) FROM decision_reviews m
                                  WHERE m.tenant_id=d.tenant_id AND m.decision_id=d.decision_id
                                    AND m.action='approve'), d.created_at)
 ORDER BY n.reviewed_at DESC LIMIT 1
"""


async def _newer_irrigation_decision(conn: Any, *, tenant_id: str, decision_id: str) -> str | None:
    return await conn.fetchval(_NEWER_DECISION_SQL, tenant_id, decision_id)


async def _admit_automatic_opening(
    conn: Any, *, tenant_id: str, auth: Any, number: int, requested_by: str
) -> str | None:
    """Start the run with its first opening, or say why this one may not follow the one before.

    The caller holds the authorization's row lock, so two callers never ask at once. Nothing here
    looks at the water or the valve's evidence: the platform does, before it asks.
    """
    signed = _mapping(_jsonish(auth["constraints"]))
    run = await conn.fetchrow(
        """SELECT * FROM decision_automatic_irrigation_runs
            WHERE tenant_id=$1::uuid AND dispatch_authorization_id=$2 FOR UPDATE""",
        tenant_id,
        auth["dispatch_authorization_id"],
    )
    if run is not None and run["ended_at"] is not None:
        return "automatic_run_ended"
    if await _newer_irrigation_decision(conn, tenant_id=tenant_id, decision_id=auth["decision_id"]):
        return automatic_run.NEWER_DECISION
    if number == 1:
        if run is not None:
            return "automatic_run_opening_already_requested"
        # One authorization has room for one CLOSE. Asked for already, it has done what a CLOSE does
        # to a run, and there would be none left to stop this one with.
        if await conn.fetchval(
            """SELECT EXISTS (SELECT 1 FROM decision_execution_requests
                 WHERE tenant_id=$1::uuid AND dispatch_authorization_id=$2)""",
            tenant_id,
            auth["dispatch_authorization_id"],
        ):
            return "automatic_run_was_closed"
        soak = signed.get("soak_sec")
        started = await conn.fetchval(
            """INSERT INTO decision_automatic_irrigation_runs
                 (tenant_id, dispatch_authorization_id, execution_plan_id, decision_id, field_id,
                  actuator_device_id, opening_count, opening_duration_sec, soak_sec, started_by)
               VALUES ($1::uuid,$2,$3,$4,$5,$6,$7,$8,$9,$10)
               ON CONFLICT DO NOTHING RETURNING dispatch_authorization_id""",
            tenant_id,
            auth["dispatch_authorization_id"],
            auth["execution_plan_id"],
            auth["decision_id"],
            auth["decision_field_id"],
            signed["actuator_device_id"],
            signed["opening_count"],
            signed["opening_duration_sec"],
            0 if soak is None else soak,
            requested_by,
        )
        return None if started else "another_automatic_run_is_live"
    if run is None:
        return "automatic_run_not_started"
    before = await conn.fetchrow(
        """SELECT r.status, extract(epoch FROM clock_timestamp() - a.claimed_at)::float8 AS age_s
             FROM decision_execution_requests r
             LEFT JOIN decision_execution_delivery_attempts a
               ON a.tenant_id=r.tenant_id AND a.execution_request_id=r.execution_request_id
            WHERE r.tenant_id=$1::uuid AND r.dispatch_authorization_id=$2 AND r.run_opening=$3""",
        tenant_id,
        auth["dispatch_authorization_id"],
        number - 1,
    )
    if before is None:
        return "automatic_run_opening_out_of_order"
    if before["status"] != "accepted" or before["age_s"] is None:
        return "automatic_run_opening_before_not_confirmed"
    # From the claim, the earliest the valve can have opened: the caller waits for the confirmed
    # CLOSE as well, which this service cannot see.
    if before["age_s"] < run["opening_duration_sec"] + run["soak_sec"]:
        return "automatic_run_soak_not_over"
    if await _run_was_closed(conn, tenant_id, run):
        return "automatic_run_was_closed"
    return None


async def _run_was_closed(conn: Any, tenant_id: str, run: Any) -> bool:
    """Whether somebody asked for a CLOSE of this run's valve since it started: a run ends with it.

    A CLOSE under the run's own authorization counts whatever its time: one that was being written
    while the first opening was admitted has the earlier time, and there is no other left to stop
    the run with. Only a CLOSE has no opening number there.
    """
    from shared.actuation_killswitch import SAFE_DIRECTION_COMMANDS, sql_is_safe_direction

    return bool(
        await conn.fetchval(
            f"""SELECT EXISTS (SELECT 1 FROM decision_execution_requests r
                 WHERE r.tenant_id=$1::uuid AND r.target_type='equipment' AND r.target_id=$2
                   AND r.requested_at >= $3
                   AND {sql_is_safe_direction("r.command_payload", "$4")})
                OR EXISTS (SELECT 1 FROM decision_execution_requests r
                 WHERE r.tenant_id=$1::uuid AND r.dispatch_authorization_id=$5
                   AND r.run_opening IS NULL)""",
            tenant_id,
            run["actuator_device_id"],
            run["started_at"],
            sorted(SAFE_DIRECTION_COMMANDS),
            run["dispatch_authorization_id"],
        )
    )


async def list_live_automatic_runs(*, tenant_id: str, limit: int = 50) -> dict[str, Any]:
    """The runs nobody has ended yet, oldest first, with their openings: the runner's work list."""
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            rows = await conn.fetch(
                """SELECT dispatch_authorization_id FROM decision_automatic_irrigation_runs
                    WHERE tenant_id=$1::uuid AND ended_at IS NULL
                    ORDER BY started_at, dispatch_authorization_id LIMIT $2""",
                tenant_id,
                limit,
            )
            items = [
                await _automatic_run_state(
                    conn, tenant_id=tenant_id, dispatch_authorization_id=row[0]
                )
                for row in rows
            ]
    finally:
        await conn.close()
    return {"authoritative": True, "read_only": True, "items": items, "count": len(items)}


async def end_automatic_run(
    *,
    tenant_id: str,
    dispatch_authorization_id: str,
    reason: str,
    ended_by: str,
    last_opening: int | None = None,
) -> dict[str, Any]:
    """End a run, once: no opening of it is accepted or handed out afterwards.

    Ending stays possible with every switch off. ``completed`` is refused unless every signed
    opening was accepted by its valve. A second ending changes nothing and returns the first.
    """
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            run = await conn.fetchrow(
                """SELECT * FROM decision_automatic_irrigation_runs
                    WHERE tenant_id=$1::uuid AND dispatch_authorization_id=$2 FOR UPDATE""",
                tenant_id,
                dispatch_authorization_id,
            )
            if run is None:
                return {"status": "not_found"}
            replay = run["ended_at"] is not None
            if not replay:
                if last_opening is not None and last_opening != await conn.fetchval(
                    """SELECT max(run_opening) FROM decision_execution_requests
                        WHERE tenant_id=$1::uuid AND dispatch_authorization_id=$2""",
                    tenant_id,
                    dispatch_authorization_id,
                ):
                    return {"status": "conflict", "reason": "automatic_run_has_moved_on"}
                if reason == automatic_run.RUN_COMPLETED:
                    accepted = await conn.fetchval(
                        """SELECT count(*) FROM decision_execution_requests
                            WHERE tenant_id=$1::uuid AND dispatch_authorization_id=$2
                              AND run_opening IS NOT NULL AND status='accepted'""",
                        tenant_id,
                        dispatch_authorization_id,
                    )
                    if accepted != run["opening_count"]:
                        return {"status": "conflict", "reason": "automatic_run_not_complete"}
                await conn.execute(
                    """UPDATE decision_automatic_irrigation_runs
                          SET ended_at=now(), end_reason=$3, ended_by=$4
                        WHERE tenant_id=$1::uuid AND dispatch_authorization_id=$2""",
                    tenant_id,
                    dispatch_authorization_id,
                    reason,
                    ended_by,
                )
                await emit_outbox_event(
                    conn,
                    tenant_id=tenant_id,
                    event_type="AUTOMATIC_IRRIGATION_RUN_ENDED",
                    aggregate_type="decision_automatic_irrigation_runs",
                    aggregate_id=dispatch_authorization_id,
                    payload={
                        "execution_plan_id": run["execution_plan_id"],
                        "field_id": run["field_id"],
                        "end_reason": reason,
                        "ended_by": ended_by,
                    },
                )
            state = await _automatic_run_state(
                conn, tenant_id=tenant_id, dispatch_authorization_id=dispatch_authorization_id
            )
    finally:
        await conn.close()
    return {"status": "ok", "replay": replay, "authoritative": True, "automatic_run": state}


def _rests_on_ledger_row(decision: Any) -> bool:
    return ledger_versions.rests_on_ledger_row(
        decision_id=decision["decision_id"],
        decision_type=decision["decision_type"],
        decision_value=_jsonish(decision["decision_value"]),
    )


# The day of a proposal is its version's; one made before versions were kept names it beside them.
_LEDGER_DAY_SQL = """
WITH proposals AS (
    SELECT decision_id, decision_type, decision_value, created_at, field_id,
           COALESCE(decision_value->'ledger_version'->'figures'->>'ledger_date',
                    decision_value->>'ledger_date') AS day
      FROM decision_record
     WHERE tenant_id = $1::uuid
       AND field_id = (SELECT field_id FROM decision_record
                        WHERE tenant_id = $1::uuid AND decision_id = $2))
SELECT o.decision_id, o.decision_type, o.decision_value,
       (o.created_at, o.decision_id) > (own.created_at, own.decision_id) AS newer,
       x.execution_request_id, x.target_type, x.command_payload, x.status, x.receipt_status,
       x.receipt_payload, NULL::float8 AS receipt_age_s, p.planned_end,
       p.operation_type AS plan_operation_type, p.target_zone_ids
  FROM proposals own
  JOIN proposals o ON o.day = own.day AND o.decision_id <> own.decision_id
  LEFT JOIN decision_execution_requests x
    ON x.tenant_id = $1::uuid AND x.decision_id = o.decision_id
  LEFT JOIN decision_execution_plans p
    ON p.tenant_id = x.tenant_id AND p.execution_plan_id = x.execution_plan_id
 WHERE own.decision_id = $2
 ORDER BY o.created_at DESC, o.decision_id DESC
"""


async def _ledger_day(conn: Any, *, tenant_id: str, decision_id: str) -> dict[str, str | None]:
    """The newest proposal of this one's field and ledger day when that is another, and another of
    the day whose request may have moved water or still may."""
    now, newer, requested = datetime.now(UTC), None, None
    for other in await conn.fetch(_LEDGER_DAY_SQL, tenant_id, decision_id):
        if not _rests_on_ledger_row(other):
            continue
        if other["newer"]:
            newer = newer or other["decision_id"]
        if other["execution_request_id"] and _may_have_moved_water(other, now=now):
            requested = requested or other["decision_id"]
    return {"newer_decision_id": newer, "requested_decision_id": requested}


def _may_have_moved_water(request: Any, *, now: datetime) -> bool:
    """False only for a valve's CLOSE, a person sent to stop, a request the adapter proves it never
    sent, and one that was still queued when its plan's window closed: nobody is handed that one any
    more."""
    layers = _command_layers(request["command_payload"])
    if not _acts(request["target_type"], layers) or _sends_a_person_to_stop(
        request, request["target_type"], layers
    ):
        return False
    if request["status"] == "queued":
        end = _as_utc(request["planned_end"])
        return end is None or (now - end).total_seconds() <= PLAN_START_SKEW_S
    receipt = _request_receipt(request) or {}
    return not (request["status"] == receipt.get("status") == "failed" and receipt["nothing_sent"])


async def _ledger_opening_refusal(
    conn: Any, *, tenant_id: str, auth: Any, vouched: str | None, target_type: str
) -> str | None:
    """Why this ledger proposal may not be requested, on this service's records. The field is locked
    until the request is committed: the next one asked for on the same day then sees it. (The
    platform locks its ledger for the comparison, and holds no connection while it asks here.)"""
    from shared.actuation_killswitch import is_safe_direction

    if not _rests_on_ledger_row(auth):
        return None
    if target_type == "task" and is_safe_direction(auth["plan_operation_type"]):
        return ledger_versions.STOP_SAYS_MORE
    await conn.execute(
        "SELECT pg_advisory_xact_lock(hashtextextended($1,0))",
        f"water-ledger-proposals:{tenant_id}:{auth['decision_field_id']}",
    )
    if _ledger_row_unvouched(auth, vouched):
        return ledger_versions.CHECK_REQUIRED
    # Plans written before the depth gate must be checked as well. A CLOSE and a person sent to
    # stop do not come here.
    if refusal := ledger_versions.plan_depth_refusal(
        _decision_value(auth["decision_value"]).get(ledger_versions.KEY),
        _jsonish(auth["constraints"]),
    ):
        return refusal
    return ledger_versions.day_refusal(
        await _ledger_day(conn, tenant_id=tenant_id, decision_id=auth["decision_id"])
    )


def _ledger_row_unvouched(auth: Any, vouched: str | None) -> bool:
    """A decision whose depth was read from the water ledger, without the platform's word that the
    row still says it. This service cannot read the ledger, so it never answers that itself."""
    value = _jsonish(auth["decision_value"])
    kept = value.get(ledger_versions.KEY) if isinstance(value, dict) else None
    version = ledger_versions.readable_version(kept)
    return version is None or vouched != version["digest"]


async def create_execution_request(
    *,
    tenant_id: str,
    dispatch_authorization_id: str,
    requested_by: str,
    payload: Any,
    ledger_version: str | None = None,
    field_unchanged: str | None = None,
    farm_deadline: str | None = None,
    farm_mode: str | None = None,
    advice_valid_until: datetime | None = None,
) -> dict[str, Any]:
    """``ledger_version``: the version the platform has just found unchanged, by its signed word.
    ``field_unchanged``: the advice receipt whose field it has just found unchanged.
    ``advice_valid_until``: the end of the time the farm lets that advice be acted on, for the
    claim. Kept only with a request that waits for its advice: never with a stop."""
    request_hash = _execution_request_hash(
        dispatch_authorization_id=dispatch_authorization_id, payload=payload
    )
    replay_query = (
        "SELECT * FROM decision_execution_requests WHERE tenant_id=$1::uuid AND idempotency_key=$2"
    )

    async def find_replay(conn: Any) -> dict[str, Any] | None:
        prior = await conn.fetchrow(replay_query, tenant_id, payload.idempotency_key)
        if prior is None:
            return None
        if prior["request_hash"] != request_hash:
            return {"status": "conflict", "reason": "idempotency_key_payload_mismatch"}
        return _authoritative_execution_request(prior, replay=True)

    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            replay = await find_replay(conn)
            if replay is not None:
                return replay
            auth = await conn.fetchrow(
                """SELECT a.dispatch_authorization_id,a.execution_plan_id,a.decision_id,a.status,
                          p.status AS plan_state,d.review_state,d.field_id AS decision_field_id,
                          d.decision_type,d.decision_value,
                          p.operation_type AS plan_operation_type,p.target_zone_ids,
                          p.required_resources,p.constraints,p.planned_start,p.planned_end,
                          to_jsonb(d) AS advice_source
                     FROM decision_dispatch_authorizations a
                     JOIN decision_execution_plans p ON p.tenant_id=a.tenant_id AND p.execution_plan_id=a.execution_plan_id
                     JOIN decision_record d ON d.tenant_id=a.tenant_id AND d.decision_id=a.decision_id
                    WHERE a.tenant_id=$1::uuid AND a.dispatch_authorization_id=$2
                    FOR UPDATE OF a""",
                tenant_id,
                dispatch_authorization_id,
            )
            if not auth:
                return {"status": "not_found"}
            if (
                auth["status"] != "authorized"
                or auth["plan_state"] != "planned"
                or auth["review_state"] != "approved"
            ):
                return {"status": "conflict", "reason": "authorization_not_executable"}
            if auth["execution_plan_id"] != payload.execution_plan_id:
                return {"status": "conflict", "reason": "execution_plan_id_mismatch"}
            if auth["decision_id"] != payload.decision_id:
                return {"status": "conflict", "reason": "decision_id_mismatch"}
            decision = _jsonish(auth["decision_value"])
            if (
                isinstance(decision, dict)
                and "task_source" in decision
                and payload.target_type != "task"
                and _acts(payload.target_type, _command_layers(payload.command_payload))
            ):
                return {"status": "conflict", "reason": "human_target_mismatch"}
            if payload.target_type == "task":
                if isinstance(decision, dict) and "dispatch_evidence" in decision:
                    field = auth["decision_field_id"]
                    if payload.target_id != _human_task_target(
                        auth, field
                    ) or payload.command_payload != {"field_id": field}:
                        return {"status": "conflict", "reason": "human_target_mismatch"}
            violation = _execution_request_plan_violation(auth, payload, now=datetime.now(UTC))
            if violation:
                # A request may have committed while we waited for the authorization lock.
                replay = await find_replay(conn)
                if replay is not None:
                    return replay
                return {"status": "conflict", "reason": violation}
            run_opening = None
            layers = _command_layers(payload.command_payload)
            opens_a_run = normalize_operation_type(
                auth["plan_operation_type"]
            ) == automatic_run.OPERATION and _opens_water(layers)
            waits = _acts(payload.target_type, layers) and not _sends_a_person_to_stop(
                auth, payload.target_type, layers
            )

            async def requested_already() -> bool:
                """Under another key. Then nothing new can come of this one, whatever became of the
                field or of its time, and it is answered below as such."""
                return await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM decision_execution_requests"
                    " WHERE tenant_id=$1::uuid AND dispatch_authorization_id=$2"
                    " AND COALESCE(run_opening, 0) = $3)",
                    tenant_id,
                    dispatch_authorization_id,
                    layers[1][automatic_run.OPENING_KEY] if opens_a_run else 0,
                )

            if waits:
                # What the approved dispatch policy allowed until a time opens nothing after it.
                if _dispatch_policy_over(decision, datetime.now(UTC)):
                    if not await requested_already():
                        return {"status": "conflict", "reason": "dispatch_policy_expired"}
                if refused := _stored_advice_refusal(
                    auth["advice_source"],
                    tenant_id=tenant_id,
                    plan_operation=auth["plan_operation_type"],
                    target_type=payload.target_type,
                    layers=layers,
                ):
                    return refused
                if question := _advice_field_question(
                    auth["advice_source"],
                    plan_operation=auth["plan_operation_type"],
                    vouched=field_unchanged,
                    target_type=payload.target_type,
                    layers=layers,
                    plan_zones=auth["target_zone_ids"],
                ):
                    if not await requested_already():
                        return question
            if waits and (
                refusal := await _ledger_opening_refusal(
                    conn,
                    tenant_id=tenant_id,
                    auth=auth,
                    vouched=ledger_version,
                    target_type=payload.target_type,
                )
            ):
                replay = await find_replay(conn)
                if replay is not None:
                    return replay
                requested = await conn.fetchval(
                    "SELECT EXISTS (SELECT 1 FROM decision_execution_requests"
                    " WHERE tenant_id=$1::uuid AND dispatch_authorization_id=$2)",
                    tenant_id,
                    dispatch_authorization_id,
                )
                reason = "execution_request_already_exists" if requested else None
                return {"status": "conflict", "reason": reason or refusal}
            policy = expiry = None
            if waits and farm_deadline is not None:
                if not field_unchanged:
                    return {"status": "conflict", "reason": "advice_field_unchecked"}
                from shared.ai.advice_farm_age import FARM_POLICY

                if farm_mode not in (None, "earliest-v1", "request-only-v1"):
                    return {"status": "conflict", "reason": "invalid_advice_mode"}
                policy = farm_mode or FARM_POLICY
                if farm_deadline != "unlimited":
                    try:
                        expiry = datetime.fromisoformat(farm_deadline)
                    except ValueError:
                        return {"status": "conflict", "reason": "invalid_advice_deadline"}
                    if expiry.tzinfo is None:
                        return {"status": "conflict", "reason": "invalid_advice_deadline"}
            # Apply the earliest signed cut-off before advancing the run. A stop
            # never waits for a farm check or for either migration.
            if waits and advice_valid_until is not None:
                if advice_valid_until.tzinfo is None:
                    return {"status": "conflict", "reason": "invalid_advice_deadline"}
                expiry = min(expiry, advice_valid_until) if expiry else advice_valid_until
                if policy:
                    policy = "earliest-v1"
            if opens_a_run:
                run_opening = layers[1][automatic_run.OPENING_KEY]
                refusal = await _admit_automatic_opening(
                    conn,
                    tenant_id=tenant_id,
                    auth=auth,
                    number=run_opening,
                    requested_by=requested_by,
                )
                if refusal:
                    replay = await find_replay(conn)
                    return replay or {"status": "conflict", "reason": refusal}
            request_id = (
                "exec_"
                + hashlib.sha256(
                    f"{tenant_id}:{dispatch_authorization_id}:{payload.idempotency_key}".encode()
                ).hexdigest()[:20]
            )
            if policy:
                column, place, keeps = (
                    ",advice_valid_until,advice_age_policy",
                    ",$14,$15",
                    [expiry, policy],
                )
            elif expiry:
                column, place, keeps = ",advice_valid_until", ",$14", [expiry]
            else:
                column, place, keeps = "", "", []
            row = await conn.fetchrow(
                f"""INSERT INTO decision_execution_requests
                   (execution_request_id,tenant_id,dispatch_authorization_id,execution_plan_id,
                    decision_id,target_type,target_id,operation_type,command_payload,status,
                    idempotency_key,request_hash,requested_by,run_opening{column})
                   VALUES ($1,$2::uuid,$3,$4,$5,$6,$7,$8,$9::jsonb,'queued',$10,$11,$12,$13{place})
                   ON CONFLICT DO NOTHING RETURNING *""",
                request_id,
                tenant_id,
                dispatch_authorization_id,
                payload.execution_plan_id,
                payload.decision_id,
                payload.target_type,
                payload.target_id,
                _request_operation_type(payload),
                _json(payload.command_payload),
                payload.idempotency_key,
                request_hash,
                requested_by,
                run_opening,
                *keeps,
            )
            if row is None:
                # The winning insert may have committed after the first replay lookup.
                replay = await find_replay(conn)
                if replay is not None:
                    return replay
                return {"status": "conflict", "reason": "execution_request_already_exists"}
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="EXECUTION_REQUEST_CREATED",
                aggregate_type="decision_execution_requests",
                aggregate_id=request_id,
                payload={
                    "dispatch_authorization_id": dispatch_authorization_id,
                    "target_type": payload.target_type,
                    "target_id": payload.target_id,
                    "operation_type": _request_operation_type(payload),
                    "status": "queued",
                },
            )
            return _authoritative_execution_request(row, replay=False)
    finally:
        await conn.close()


def _delivery_token_hash(token: str) -> str:
    return hashlib.sha256(token.encode()).hexdigest()


def _authoritative_delivery(row: Any, *, replay: bool) -> dict[str, Any]:
    claimed_at = row["claimed_at"]
    return {
        "status": "ok",
        "replay": replay,
        "authoritative": True,
        "persisted": True,
        "delivery_attempt_id": row["delivery_attempt_id"],
        "execution_request_id": row["execution_request_id"],
        "adapter_id": row["adapter_id"],
        "adapter_kind": row["adapter_kind"],
        "delivery_state": "delivering",
        "claimed_at": claimed_at.isoformat() if hasattr(claimed_at, "isoformat") else claimed_at,
        "claim_age_s": row.get("claim_age_s"),
    }


def _require_farm_age_at_claim() -> bool:
    return os.getenv("ADVICE_FARM_CLAIM_POLICY", "").strip() == "earliest-v1"


async def list_queued_execution_requests(
    *, tenant_id: str, target_type: str | None = None, limit: int = 20
) -> dict[str, Any]:
    """ACTUATOR-DISPATCH-CONSUMER: discovery feed for queued execution requests.

    Read-only: the downstream adapter (task provider / physical actuator) enumerates
    queued work here, then claims each item atomically via the existing WX-10.11b
    claim endpoint. Rows already claimed for delivery are excluded — two adapters
    polling concurrently still converge because the claim itself is the atomic gate.

    CLOSE/stop commands come first (``closes_first``), then the oldest: under an engaged kill
    switch the openings stay queued, and a page full of them hid the CLOSE behind them.

    A request whose advice is past the farm's limit is left out: its claim would be refused at every
    poll. The end is read through the row's JSON, for this list, and the CLOSE in it, does not wait
    for migration 042 either.
    """
    from shared.actuation_killswitch import SAFE_DIRECTION_COMMANDS, sql_is_safe_direction

    conn = await _connect()
    try:
        async with conn.transaction():
            # 037 forces tenant RLS on execution requests/attempts: bind first.
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            rows = await conn.fetch(
                f"""SELECT r.execution_request_id, r.decision_id, r.execution_plan_id,
                          r.dispatch_authorization_id, r.target_type, r.target_id,
                          r.operation_type, r.command_payload, r.requested_at
                   FROM decision_execution_requests r
                   WHERE r.tenant_id = $1::uuid AND r.status = 'queued'
                     AND ($2::text IS NULL OR r.target_type = $2)
                     AND NOT EXISTS (
                       SELECT 1 FROM decision_execution_delivery_attempts a
                       WHERE a.tenant_id = r.tenant_id
                         AND a.execution_request_id = r.execution_request_id
                         AND a.receipt_id IS NULL
                     )
                     AND r.requested_at >= now() - $4::double precision * interval '1 second'
                     AND COALESCE(
                       (to_jsonb(r)->>'advice_valid_until')::timestamptz > now(), true)
                     AND EXISTS (
                       SELECT 1 FROM decision_execution_plans p
                       WHERE p.tenant_id=r.tenant_id AND p.execution_plan_id=r.execution_plan_id
                         AND (p.planned_end IS NULL OR p.planned_end >= now())
                         AND (p.planned_start IS NULL
                              OR p.planned_start <= now() + $5::double precision * interval '1 second')
                     )
                   ORDER BY {sql_is_safe_direction("r.command_payload", "$6")} DESC,
                            r.requested_at
                   LIMIT $3""",
                tenant_id,
                target_type,
                limit,
                _execution_request_max_age_s(),
                PLAN_START_SKEW_S,
                sorted(SAFE_DIRECTION_COMMANDS),
            )
        items = []
        for r in rows:
            item = dict(r)
            item["command_payload"] = _jsonish(item.get("command_payload"))
            item["requested_at"] = _iso(item["requested_at"])
            items.append(item)
        return {
            "authoritative": True,
            "persisted": True,
            "read_only": True,
            "closes_first": True,
            "items": items,
            "count": len(items),
        }
    finally:
        await conn.close()


async def list_inflight_execution_requests(
    *, tenant_id: str, adapter_id: str, target_type: str | None = None, limit: int = 20
) -> dict[str, Any]:
    """Recovery feed for requests claimed by this adapter but missing a terminal receipt."""
    from shared.actuation_killswitch import SAFE_DIRECTION_COMMANDS, sql_is_safe_direction

    conn = await _connect()
    try:
        async with conn.transaction():
            # 037 forces tenant RLS on execution requests/attempts: bind first.
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            rows = await conn.fetch(
                f"""SELECT r.execution_request_id, r.decision_id, r.execution_plan_id,
                          r.dispatch_authorization_id, r.target_type, r.target_id,
                          r.operation_type, r.command_payload, r.requested_at, a.claimed_at
                   FROM decision_execution_requests r
                   JOIN decision_execution_delivery_attempts a
                     ON a.tenant_id=r.tenant_id
                    AND a.execution_request_id=r.execution_request_id
                   WHERE r.tenant_id=$1::uuid AND r.status='delivering'
                     AND a.adapter_id=$2 AND a.receipt_id IS NULL
                     AND ($3::text IS NULL OR r.target_type=$3)
                     AND r.requested_at >= now() - $5::double precision * interval '1 second'
                     AND EXISTS (
                       SELECT 1 FROM decision_execution_plans p
                       WHERE p.tenant_id=r.tenant_id AND p.execution_plan_id=r.execution_plan_id
                         AND (p.planned_end IS NULL OR p.planned_end >= now())
                     )
                   ORDER BY {sql_is_safe_direction("r.command_payload", "$6")} DESC,
                            a.claimed_at
                   LIMIT $4""",
                tenant_id,
                adapter_id,
                target_type,
                limit,
                _execution_request_max_age_s(),
                sorted(SAFE_DIRECTION_COMMANDS),
            )
        items = []
        for r in rows:
            item = dict(r)
            item["command_payload"] = _jsonish(item.get("command_payload"))
            item["requested_at"] = _iso(item.get("requested_at"))
            item["claimed_at"] = _iso(item.get("claimed_at"))
            items.append(item)
        return {
            "authoritative": True,
            "persisted": True,
            "read_only": True,
            "closes_first": True,
            "items": items,
            "count": len(items),
        }
    finally:
        await conn.close()


async def _later_close_requested_at(conn: Any, request: Any) -> str | None:
    """When a CLOSE to the same target was asked for at or after ``request``, an OPEN; else None.

    The adapter must not send the OPEN after that CLOSE. It knows the CLOSE commands it recorded;
    this answer also covers one it sent while its own database was down, before a restart, or on
    another replica. Whatever became of the CLOSE, its request counts, but not before its plan
    starts: a stop scheduled for later says nothing about an opening now.
    """
    from shared.actuation_killswitch import (
        SAFE_DIRECTION_COMMANDS,
        is_safe_direction,
        sql_is_safe_direction,
    )

    command = _jsonish(request["command_payload"])
    if request["target_type"] != "equipment" or not isinstance(command, dict):
        return None
    if is_safe_direction(command.get("command") or command.get("cmd")):
        return None
    latest = await conn.fetchval(
        f"""SELECT max(r.requested_at)
             FROM decision_execution_requests r
             JOIN decision_execution_plans p
               ON p.tenant_id=r.tenant_id AND p.execution_plan_id=r.execution_plan_id
            WHERE r.tenant_id=$1::uuid AND r.target_type='equipment' AND r.target_id=$2
              AND r.requested_at >= $3
              AND {sql_is_safe_direction("r.command_payload", "$4")}
              AND (r.status <> 'queued' OR p.planned_start IS NULL
                   OR p.planned_start <= now() + $5::double precision * interval '1 second')""",
        str(request["tenant_id"]),
        request["target_id"],
        request["requested_at"],
        sorted(SAFE_DIRECTION_COMMANDS),
        PLAN_START_SKEW_S,
    )
    return _iso(latest) if latest is not None else None


async def _automatic_opening_not_claimable(conn: Any, request: Any) -> str | None:
    """Why an opening of a sealed run may no longer be handed to the adapter, or None.

    A CLOSE is never asked: it has no opening number. The run's row is locked, so an ending
    waits for this claim or is seen by it.
    """
    if not automatic_run.automatic_runner_enabled():
        return automatic_run.NO_RUNNER
    standing = await conn.fetchrow(
        """SELECT u.ended_at, u.started_at, u.actuator_device_id, u.dispatch_authorization_id,
                  u.decision_id, a.status AS authorization_state, p.status AS plan_state, d.review_state
             FROM decision_automatic_irrigation_runs u
             JOIN decision_dispatch_authorizations a
               ON a.tenant_id=u.tenant_id
              AND a.dispatch_authorization_id=u.dispatch_authorization_id
             JOIN decision_execution_plans p
               ON p.tenant_id=a.tenant_id AND p.execution_plan_id=a.execution_plan_id
             JOIN decision_record d ON d.tenant_id=a.tenant_id AND d.decision_id=a.decision_id
            WHERE u.tenant_id=$1::uuid AND u.dispatch_authorization_id=$2
              FOR SHARE OF u""",
        str(request["tenant_id"]),
        request["dispatch_authorization_id"],
    )
    if standing is None or standing["ended_at"] is not None:
        return "automatic_run_ended"
    if (standing["authorization_state"], standing["plan_state"], standing["review_state"]) != (
        "authorized",
        "planned",
        "approved",
    ):
        return "authorization_not_executable"
    if await _newer_irrigation_decision(
        conn, tenant_id=str(request["tenant_id"]), decision_id=standing["decision_id"]
    ):
        return automatic_run.NEWER_DECISION
    # Asked again here: a CLOSE that was being written while this opening was admitted was not seen
    # then, and carries the earlier time, so the adapter would not count it either.
    if await _run_was_closed(conn, str(request["tenant_id"]), standing):
        return "automatic_run_was_closed"
    return None


async def claim_execution_request(
    *,
    tenant_id: str,
    execution_request_id: str,
    adapter_id: str,
    adapter_kind: str,
    delivery_token: str,
) -> dict[str, Any]:
    token_hash = _delivery_token_hash(delivery_token)
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            request = await conn.fetchrow(
                "SELECT * FROM decision_execution_requests WHERE tenant_id=$1::uuid AND execution_request_id=$2 FOR UPDATE",
                tenant_id,
                execution_request_id,
            )
            if not request:
                return {"status": "not_found"}
            # The original claim time is immutable. Use the database clock on every replay
            # so the adapter can apply a conservative monotonic deadline without clock sharing.
            prior = await conn.fetchrow(
                """SELECT *,
                          EXTRACT(EPOCH FROM clock_timestamp() - claimed_at)::double precision AS claim_age_s
                     FROM decision_execution_delivery_attempts
                    WHERE tenant_id=$1::uuid AND execution_request_id=$2""",
                tenant_id,
                execution_request_id,
            )
            if prior:
                if (
                    prior["adapter_id"] != adapter_id
                    or prior["adapter_kind"] != adapter_kind
                    or prior["delivery_token_hash"] != token_hash
                ):
                    return {"status": "conflict", "reason": "execution_request_already_claimed"}
                if prior["receipt_id"] is not None:
                    return {"status": "conflict", "reason": "execution_request_already_receipted"}
            if request["status"] != ("delivering" if prior else "queued"):
                return {"status": "conflict", "reason": "execution_request_not_queued"}
            if request["target_type"] != adapter_kind:
                return {"status": "conflict", "reason": "adapter_kind_mismatch"}
            # A queued request is a command for *then*: one released hours later (kill-switch
            # cleared, adapter back online) must not fire. Refuse without a status change — the
            # schema has no expired state, and 'failed' without a receipt would break the
            # receipt-backed terminal contract.
            now = datetime.now(UTC)
            requested_at = _as_utc(request["requested_at"])
            if (
                requested_at is None
                or (now - requested_at).total_seconds() > _execution_request_max_age_s()
            ):
                return {"status": "conflict", "reason": "execution_request_expired"}
            run_over = None
            if request.get("run_opening") is not None:
                run_over = await _automatic_opening_not_claimable(conn, request)
                if run_over and not prior:
                    return {"status": "conflict", "reason": run_over}
            plan = await conn.fetchrow(
                """SELECT p.planned_start, p.planned_end, p.operation_type AS plan_operation_type,
                          p.target_zone_ids, to_jsonb(d) AS advice_source
                     FROM decision_execution_plans p
                     JOIN decision_record d
                       ON d.tenant_id=p.tenant_id AND d.decision_id=p.decision_id
                    WHERE p.tenant_id=$1::uuid AND p.execution_plan_id=$2""",
                tenant_id,
                request["execution_plan_id"],
            )
            if plan is None:
                return {"status": "conflict", "reason": "execution_plan_not_found"}
            if _plan_expired(plan["planned_end"], now):
                return {"status": "conflict", "reason": "plan_expired"}
            if _plan_not_started(plan["planned_start"], now):
                return {"status": "conflict", "reason": "plan_not_started"}
            layers = _command_layers(request["command_payload"])
            # Asked again: a request may have been stored before the rule of the one who took it.
            if _opens_under_a_closing_plan(
                plan["plan_operation_type"], request["target_type"], layers
            ):
                run_over = run_over or "closing_plan_opens_nothing"
                if not prior:
                    return {"status": "conflict", "reason": "closing_plan_opens_nothing"}
            evidence_end = policy = None
            if _acts(request["target_type"], layers) and not _sends_a_person_to_stop(
                plan, request["target_type"], layers
            ):
                refused = _stored_advice_refusal(
                    plan["advice_source"],
                    tenant_id=tenant_id,
                    plan_operation=plan["plan_operation_type"],
                    target_type=request["target_type"],
                    layers=layers,
                )
                if refused and not prior:
                    return refused
                run_over = run_over or (refused and refused["reason"])
                # The approved dispatch policy may have ended since the request: asked below.
                policy = _jsonish(plan["advice_source"]).get("decision_value")
                # 042 deadlines always apply, including rows created before 043. A
                # later policy can require an attestation, never extend the expiry.
                evidence_end = request.get("advice_valid_until")
                if evidence_end is not None:
                    if evidence_end <= datetime.now(UTC):
                        run_over = run_over or FARM_AGE_REFUSED
                elif _require_farm_age_at_claim():
                    from shared.ai.advice_audit_receipt import RECEIPT_KEY
                    from shared.ai.advice_farm_age import FARM_POLICY

                    source = _jsonish(plan["advice_source"])
                    value = source.get("decision_value")
                    cited = isinstance(value, dict) and value.get(RECEIPT_KEY) is not None
                    if (
                        cited
                        and source.get("field_id")
                        and request.get("advice_age_policy")
                        not in (FARM_POLICY, "earliest-v1", "request-only-v1")
                    ):
                        run_over = run_over or "farm_advice_deadline_unchecked"
                if run_over and not prior:
                    return {"status": "conflict", "reason": run_over}
                from live_claim import refusal

                run_over = run_over or await refusal(
                    conn,
                    request,
                    _jsonish(plan["advice_source"]),
                    production=_production_environment(),
                )
                if run_over and not prior:
                    return {"status": "conflict", "reason": run_over}
            # The close lookup can wait behind other work. Sample the clock after
            # that final read so the adapter never inherits the time spent waiting.
            later_close = await _later_close_requested_at(conn, request)
            now = datetime.now(UTC)
            if (now - requested_at).total_seconds() > _execution_request_max_age_s():
                run_over = run_over or "execution_request_expired"
            if _plan_expired(plan["planned_end"], now):
                run_over = run_over or "plan_expired"
            planned_end = _as_utc(plan["planned_end"])
            if evidence_end is not None:
                planned_end = min(planned_end or evidence_end, evidence_end)
                if evidence_end <= now:
                    run_over = run_over or FARM_AGE_REFUSED
            if _dispatch_policy_over(policy, now):
                run_over = run_over or "dispatch_policy_expired"
            elif policy_end := _as_utc((_dispatch_evidence(policy) or {}).get("valid_until")):
                planned_end = min(planned_end or policy_end, policy_end)
            if run_over and not prior:
                return {"status": "conflict", "reason": run_over}
            at_dispatch = {
                "dispatch_authorization_id": request["dispatch_authorization_id"],
                "later_close_requested_at": later_close,
                "plan_window_remaining_s": (planned_end - now).total_seconds()
                if planned_end
                else None,
            }
            if run_over:
                # Its adapter already claimed it and may have sent it: it is answered, so that the
                # request gets a receipt instead of staying in delivery for ever. No time is left,
                # which every adapter refuses to open in.
                at_dispatch["plan_window_remaining_s"] = 0.0
            if prior:
                return {**_authoritative_delivery(prior, replay=True), **at_dispatch}
            attempt_id = (
                "del_"
                + hashlib.sha256(f"{tenant_id}:{execution_request_id}".encode()).hexdigest()[:20]
            )
            row = await conn.fetchrow(
                """INSERT INTO decision_execution_delivery_attempts
                   (delivery_attempt_id,tenant_id,execution_request_id,adapter_id,adapter_kind,delivery_token_hash)
                   VALUES ($1,$2::uuid,$3,$4,$5,$6)
                   RETURNING *, EXTRACT(EPOCH FROM clock_timestamp() - claimed_at)::double precision AS claim_age_s""",
                attempt_id,
                tenant_id,
                execution_request_id,
                adapter_id,
                adapter_kind,
                token_hash,
            )
            await conn.execute(
                "UPDATE decision_execution_requests SET status='delivering' WHERE tenant_id=$1::uuid AND execution_request_id=$2",
                tenant_id,
                execution_request_id,
            )
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="EXECUTION_REQUEST_CLAIMED",
                aggregate_type="decision_execution_requests",
                aggregate_id=execution_request_id,
                payload={
                    "delivery_attempt_id": attempt_id,
                    "adapter_id": adapter_id,
                    "adapter_kind": adapter_kind,
                },
            )
            return {**_authoritative_delivery(row, replay=False), **at_dispatch}
    finally:
        await conn.close()


async def record_execution_receipt(
    *,
    tenant_id: str,
    execution_request_id: str,
    adapter_id: str,
    delivery_token: str,
    receipt_id: str,
    receipt_status: str,
    receipt_payload: dict[str, Any],
) -> dict[str, Any]:
    token_hash = _delivery_token_hash(delivery_token)
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            # Same lock order as claim_execution_request: request row first, then the attempt.
            request = await conn.fetchrow(
                "SELECT status FROM decision_execution_requests WHERE tenant_id=$1::uuid AND execution_request_id=$2 FOR UPDATE",
                tenant_id,
                execution_request_id,
            )
            attempt = await conn.fetchrow(
                "SELECT * FROM decision_execution_delivery_attempts WHERE tenant_id=$1::uuid AND execution_request_id=$2 FOR UPDATE",
                tenant_id,
                execution_request_id,
            )
            if not attempt:
                return {"status": "not_found"}
            if attempt["adapter_id"] != adapter_id or attempt["delivery_token_hash"] != token_hash:
                return {"status": "conflict", "reason": "delivery_claim_mismatch"}
            if attempt["receipt_id"] is not None:
                same = (
                    attempt["receipt_id"] == receipt_id
                    and attempt["receipt_status"] == receipt_status
                    and (
                        (
                            json.loads(attempt["receipt_payload"])
                            if isinstance(attempt["receipt_payload"], str)
                            else (attempt["receipt_payload"] or {})
                        )
                        == (receipt_payload or {})
                    )
                )
                if not same:
                    return {"status": "conflict", "reason": "receipt_already_recorded"}
                received_at = attempt["received_at"]
                return {
                    "status": "ok",
                    "replay": True,
                    "authoritative": True,
                    "persisted": True,
                    "execution_request_id": execution_request_id,
                    "receipt_id": receipt_id,
                    "execution_state": receipt_status,
                    "received_at": received_at.isoformat()
                    if hasattr(received_at, "isoformat")
                    else received_at,
                }
            if not request or request["status"] != "delivering":
                return {"status": "conflict", "reason": "execution_request_not_delivering"}
            row = await conn.fetchrow(
                """UPDATE decision_execution_delivery_attempts
                   SET receipt_id=$3,receipt_status=$4,receipt_payload=$5::jsonb,received_at=now()
                   WHERE tenant_id=$1::uuid AND execution_request_id=$2 RETURNING *""",
                tenant_id,
                execution_request_id,
                receipt_id,
                receipt_status,
                _json(receipt_payload),
            )
            await conn.execute(
                """UPDATE decision_execution_requests
                   SET status=$3,receipt_id=$4,receipt_status=$3,receipt_payload=$5::jsonb,received_at=now()
                   WHERE tenant_id=$1::uuid AND execution_request_id=$2""",
                tenant_id,
                execution_request_id,
                receipt_status,
                receipt_id,
                _json(receipt_payload),
            )
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="EXECUTION_RECEIPT_RECORDED",
                aggregate_type="decision_execution_requests",
                aggregate_id=execution_request_id,
                payload={
                    "receipt_id": receipt_id,
                    "receipt_status": receipt_status,
                    "adapter_id": adapter_id,
                },
            )
            received_at = row["received_at"]
            return {
                "status": "ok",
                "replay": False,
                "authoritative": True,
                "persisted": True,
                "execution_request_id": execution_request_id,
                "receipt_id": receipt_id,
                "execution_state": receipt_status,
                "received_at": received_at.isoformat()
                if hasattr(received_at, "isoformat")
                else received_at,
            }
    finally:
        await conn.close()


def _execution_outcome_hash(*, execution_request_id: str, payload: Any) -> str:
    blob = json.dumps(
        {
            "execution_request_id": execution_request_id,
            "execution_plan_id": payload.execution_plan_id,
            "dispatch_authorization_id": payload.dispatch_authorization_id,
            "decision_id": payload.decision_id,
            "receipt_id": payload.receipt_id,
            "verification_state": payload.verification_state,
            "evidence_snapshot_id": payload.evidence_snapshot_id,
            "actual": payload.actual,
            "metrics": payload.metrics,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def _authoritative_execution_outcome(row: Any, *, replay: bool) -> dict[str, Any]:
    verified_at = row["verified_at"]
    return {
        "status": "ok",
        "replay": replay,
        "authoritative": True,
        "persisted": True,
        "outcome_id": row["outcome_id"],
        "execution_request_id": row["execution_request_id"],
        "execution_plan_id": row["execution_plan_id"],
        "dispatch_authorization_id": row["dispatch_authorization_id"],
        "decision_id": row["decision_id"],
        "receipt_id": row["receipt_id"],
        "verification_state": row["verification_state"],
        "evidence_snapshot_id": row["evidence_snapshot_id"],
        "success": row["success"],
        "verified_by": row["verified_by"],
        "verified_at": verified_at.isoformat()
        if hasattr(verified_at, "isoformat")
        else verified_at,
    }


def _has_metered_outcome(source, payload, *, tenant_id, verified_by, execution_request_id):
    from shared import irrigation_outcome_receipt as proof

    receipt = _jsonish(source.get("receipt_payload"))
    if (
        source.get("target_type") != "equipment"
        or source.get("operation_type") != "irrigation"
        or not isinstance(receipt, dict)
        or receipt.get("adapter") != "actuator-service"
        or receipt.get("command") != "open"
        or receipt.get("device_id") != source.get("target_id")
        or receipt.get("actuator_mode") != "real"
        or receipt.get("published") is not True
        or receipt.get("simulated", False) is not False
        or receipt.get("publish_only", False) is not False
        or receipt.get("device_validation") != "ok"
        or not getattr(payload, "irrigation_receipt", None)
    ):
        return False
    scope = proof.binding(
        tenant_id=tenant_id,
        field_id=source["field_id"],
        season_id=source["season_id"],
        request_id=execution_request_id,
        wire_id=proof.open_wire_id(_jsonish(source["command_payload"]), execution_request_id),
        device_id=source["target_id"],
        verified_by=verified_by,
        request=payload.model_dump(),
    )
    return proof.matches(
        scope, payload.irrigation_receipt, actual=payload.actual, metrics=payload.metrics
    )


def _equipment_receipt_evidence_gap(receipt_payload: Any) -> str:
    """Explain why the adapter's delivery receipt cannot attest physical execution."""
    receipt = _jsonish(receipt_payload)
    if not isinstance(receipt, dict):
        return "receipt_lacks_actuator_evidence"
    mode = str(receipt.get("actuator_mode") or "").strip().lower()
    if receipt.get("simulated") not in (None, False) or mode == "simulation":
        return "receipt_simulated"
    if mode != "real":
        return "receipt_not_real_actuator"
    if receipt.get("published") is not True:
        return "receipt_not_published"
    device_acked = (
        receipt.get("device_ack") is True or receipt.get("delivery_state") == "device_acked"
    )
    if receipt.get("publish_only") not in (None, False) or not device_acked:
        return "receipt_lacks_device_ack"
    # The signed device ACK belongs to actuator-service. No independent acknowledgment
    # or field measurement bound to this execution request is available to this verifier.
    return "independent_equipment_evidence_unavailable"


async def _outcome_evidence_reference_error(
    conn: Any, *, tenant_id: str, evidence_snapshot_id: Any, decision_id: str
) -> str | None:
    """Resolve a ``veg_`` evidence id against this tenant's vegetation snapshots."""
    if not isinstance(evidence_snapshot_id, str) or not evidence_snapshot_id.startswith("veg_"):
        return None
    if not VEGETATION_SNAPSHOT_ID_RE.fullmatch(evidence_snapshot_id):
        return "invalid_snapshot_id"
    row = await conn.fetchrow(
        """SELECT v.field_id AS snapshot_field_id, d.field_id AS decision_field_id
             FROM decision_vegetation_snapshots v
             LEFT JOIN decision_record d
               ON d.tenant_id=v.tenant_id AND d.decision_id=$3
            WHERE v.tenant_id=$1::uuid AND v.snapshot_id=$2""",
        tenant_id,
        evidence_snapshot_id,
        decision_id,
    )
    if not row:
        return "unknown_evidence_snapshot"
    if row["decision_field_id"] and row["decision_field_id"] != row["snapshot_field_id"]:
        return "evidence_snapshot_field_mismatch"
    return None


async def verify_execution_outcome(
    *, tenant_id: str, execution_request_id: str, verified_by: str, payload: Any
) -> dict[str, Any]:
    from execution_review_queue import has_observation, mismatched_scope

    request_hash = _execution_outcome_hash(
        execution_request_id=execution_request_id, payload=payload
    )
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            prior = await conn.fetchrow(
                "SELECT * FROM outcome_record WHERE tenant_id=$1::uuid AND idempotency_key=$2",
                tenant_id,
                payload.idempotency_key,
            )
            if prior and prior["request_hash"] != request_hash:
                return {"status": "conflict", "reason": "idempotency_key_payload_mismatch"}
            source = await conn.fetchrow(
                """SELECT r.execution_request_id,r.execution_plan_id,r.dispatch_authorization_id,
                          r.decision_id,r.status,r.receipt_id,r.receipt_status,
                          r.target_type,r.target_id,r.operation_type,r.command_payload,
                          r.receipt_payload,r.requested_by,d.field_id,
                          COALESCE(d.season_id,d.decision_value->>'season_id') AS season_id,
                          a.receipt_id AS attempt_receipt_id,
                          a.receipt_status AS attempt_receipt_status
                     FROM decision_execution_requests r
                     JOIN decision_record d
                       ON d.tenant_id=r.tenant_id AND d.decision_id=r.decision_id
                     JOIN decision_execution_delivery_attempts a
                       ON a.tenant_id=r.tenant_id AND a.execution_request_id=r.execution_request_id
                    WHERE r.tenant_id=$1::uuid AND r.execution_request_id=$2
                    FOR UPDATE OF r,a FOR SHARE OF d""",
                tenant_id,
                execution_request_id,
            )
            if not source:
                return {"status": "not_found"}
            if source["status"] not in {"accepted", "failed"} or not source["receipt_id"]:
                return {"status": "conflict", "reason": "execution_request_not_terminal"}
            checks = {
                "execution_plan_id_mismatch": source["execution_plan_id"]
                == payload.execution_plan_id,
                "dispatch_authorization_id_mismatch": source["dispatch_authorization_id"]
                == payload.dispatch_authorization_id,
                "decision_id_mismatch": source["decision_id"] == payload.decision_id,
                "receipt_id_mismatch": source["receipt_id"]
                == payload.receipt_id
                == source["attempt_receipt_id"],
            }
            for reason, ok in checks.items():
                if not ok:
                    return {"status": "conflict", "reason": reason}
            # A verified success becomes success=True, which learning attribution and model
            # evaluation consume as ground truth. It is only admissible when the actuator itself
            # reported the command accepted — on both the request and its delivery attempt.
            if payload.verification_state == "verified_success" and not (
                source["status"] == "accepted"
                and source["receipt_status"] == "accepted"
                and source["attempt_receipt_status"] == "accepted"
            ):
                return {"status": "conflict", "reason": "receipt_not_accepted"}
            # An equipment receipt of "accepted" means only "published to the broker" (or, in
            # simulation, not even that). Ground truth needs a real actuator and a device ack.
            if (
                payload.verification_state == "verified_success"
                and source.get("target_type") != "task"
                and not _has_metered_outcome(
                    source,
                    payload,
                    tenant_id=tenant_id,
                    verified_by=verified_by,
                    execution_request_id=execution_request_id,
                )
            ):
                return {
                    "status": "conflict",
                    "reason": _equipment_receipt_evidence_gap(source.get("receipt_payload")),
                }
            if same_actor(source.get("requested_by"), verified_by):
                return {"status": "conflict", "reason": "independent_verifier_required"}
            if mismatched_scope(source, payload.actual):
                return {"status": "conflict", "reason": "verification_scope_mismatch"}
            if prior:
                if prior["verified_by"] != verified_by:
                    return {"status": "conflict", "reason": "idempotency_key_actor_mismatch"}
                return _authoritative_execution_outcome(prior, replay=True)
            if not has_observation(payload.actual, payload.metrics):
                return {"status": "conflict", "reason": "independent_observation_required"}
            # A vegetation-namespaced evidence id claims to be evidence this service holds: it
            # must resolve, for this tenant (RLS + explicit tenant filter), to a snapshot of the
            # decision's own field. Other evidence ids are held to the format at the HTTP edge.
            # Checked after the idempotent replay: a byte-identical retry of an outcome already
            # stored returns that stored outcome and stores nothing new, so it is not re-judged.
            reason = await _outcome_evidence_reference_error(
                conn,
                tenant_id=tenant_id,
                evidence_snapshot_id=payload.evidence_snapshot_id,
                decision_id=payload.decision_id,
            )
            if reason:
                return {"status": "conflict", "reason": reason}
            outcome_id = (
                "out_"
                + hashlib.sha256(
                    f"{tenant_id}:{execution_request_id}:{payload.idempotency_key}".encode()
                ).hexdigest()[:20]
            )
            success = payload.verification_state == "verified_success"
            row = await conn.fetchrow(
                """INSERT INTO outcome_record
                   (outcome_id,tenant_id,decision_id,field_id,region,planned,actual,metrics,success,created_by,
                    idempotency_key,execution_request_id,dispatch_authorization_id,execution_plan_id,
                    receipt_id,verification_state,evidence_snapshot_id,verified_by,verified_at,request_hash)
                   VALUES($1,$2::uuid,$3::text,
                          (SELECT d.field_id FROM decision_record d WHERE d.tenant_id=$2::uuid AND d.decision_id=$3::text),
                          (SELECT d.region FROM decision_record d WHERE d.tenant_id=$2::uuid AND d.decision_id=$3::text),
                          '{}'::jsonb,$4::jsonb,$5::jsonb,$6,$7::text,$8,$9,$10,$11,$12,$13,$14,$7::text,now(),$15)
                   ON CONFLICT DO NOTHING RETURNING *""",
                outcome_id,
                tenant_id,
                payload.decision_id,
                _json(payload.actual),
                _json(payload.metrics),
                success,
                verified_by,
                payload.idempotency_key,
                execution_request_id,
                payload.dispatch_authorization_id,
                payload.execution_plan_id,
                payload.receipt_id,
                payload.verification_state,
                payload.evidence_snapshot_id,
                request_hash,
            )
            if row is None:
                concurrent = await conn.fetchrow(
                    "SELECT * FROM outcome_record WHERE tenant_id=$1::uuid AND execution_request_id=$2",
                    tenant_id,
                    execution_request_id,
                )
                if concurrent and concurrent["request_hash"] == request_hash:
                    if concurrent["verified_by"] != verified_by:
                        return {"status": "conflict", "reason": "idempotency_key_actor_mismatch"}
                    return _authoritative_execution_outcome(concurrent, replay=True)
                return {"status": "conflict", "reason": "execution_outcome_already_exists"}
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="EXECUTION_OUTCOME_VERIFIED",
                aggregate_type="outcome_record",
                aggregate_id=outcome_id,
                payload={
                    "execution_request_id": execution_request_id,
                    "decision_id": payload.decision_id,
                    "verification_state": payload.verification_state,
                    "evidence_snapshot_id": payload.evidence_snapshot_id,
                },
            )
            return _authoritative_execution_outcome(row, replay=False)
    finally:
        await conn.close()


def _learning_attribution_hash(*, outcome_id: str, payload: Any) -> str:
    blob = json.dumps(
        {
            "outcome_id": outcome_id,
            "model_id": payload.model_id,
            "feature_set_id": payload.feature_set_id,
            "attribution_method": payload.attribution_method,
            "label": payload.label,
            "weight": payload.weight,
            "evidence_snapshot_id": payload.evidence_snapshot_id,
            "metadata": payload.metadata,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def _authoritative_learning_attribution(row: Any, *, replay: bool) -> dict[str, Any]:
    attributed_at = row["attributed_at"]
    return {
        "status": "ok",
        "replay": replay,
        "authoritative": True,
        "persisted": True,
        "learning_attribution_id": row["learning_attribution_id"],
        "outcome_id": row["outcome_id"],
        "decision_id": row["decision_id"],
        "execution_request_id": row["execution_request_id"],
        "model_id": row["model_id"],
        "feature_set_id": row["feature_set_id"],
        "field_id": row["field_id"],
        "season_id": row["season_id"],
        "crop_id": row["crop_id"],
        "cultivar_id": row["cultivar_id"],
        "agronomic_context_snapshot_id": row["agronomic_context_snapshot_id"],
        "vegetation_snapshot_id": row["vegetation_snapshot_id"],
        "field_historical_context_snapshot_id": row["field_historical_context_snapshot_id"],
        "feature_manifest_id": row["feature_manifest_id"],
        "feature_manifest_hash": row["feature_manifest_hash"],
        "attribution_method": row["attribution_method"],
        "label": row["label"],
        "weight": float(row["weight"]),
        "evidence_snapshot_id": row["evidence_snapshot_id"],
        "learning_state": row["learning_state"],
        "attributed_by": row["attributed_by"],
        "attributed_at": attributed_at.isoformat()
        if hasattr(attributed_at, "isoformat")
        else attributed_at,
    }


async def create_learning_attribution(
    *, tenant_id: str, outcome_id: str, attributed_by: str, payload: Any
) -> dict[str, Any]:
    """WX-10.13: persist attribution lineage only; never fit or mutate a model."""
    from execution_review_queue import has_observation, mismatched_scope

    request_hash = _learning_attribution_hash(outcome_id=outcome_id, payload=payload)
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            prior = await conn.fetchrow(
                "SELECT * FROM decision_learning_attributions WHERE tenant_id=$1::uuid AND idempotency_key=$2",
                tenant_id,
                payload.idempotency_key,
            )
            if prior and prior["request_hash"] != request_hash:
                return {"status": "conflict", "reason": "idempotency_key_payload_mismatch"}
            source = await conn.fetchrow(
                """SELECT o.outcome_id,o.decision_id,o.execution_request_id,o.verification_state,
                          o.evidence_snapshot_id,o.success,o.actual,o.metrics,er.status AS execution_state,
                          er.receipt_id,er.receipt_status,er.target_type,
                          d.field_id,d.season_id,d.decision_value->>'season_id' AS embedded_season,
                          d.crop_id,d.cultivar_id,
                          d.agronomic_context_snapshot_id,d.vegetation_snapshot_id,
                          d.field_historical_context_snapshot_id,d.feature_manifest_id,d.feature_manifest_hash
                     FROM outcome_record o
                     JOIN decision_record d
                       ON d.tenant_id=o.tenant_id AND d.decision_id=o.decision_id
                     JOIN decision_execution_requests er
                       ON er.tenant_id=o.tenant_id AND er.execution_request_id=o.execution_request_id
                      AND er.decision_id=o.decision_id
                      AND (o.receipt_id IS NULL OR o.receipt_id=er.receipt_id)
                      AND (o.execution_plan_id IS NULL OR o.execution_plan_id=er.execution_plan_id)
                      AND (o.dispatch_authorization_id IS NULL
                           OR o.dispatch_authorization_id=er.dispatch_authorization_id)
                    WHERE o.tenant_id=$1::uuid AND o.outcome_id=$2
                    FOR SHARE OF o,d,er""",
                tenant_id,
                outcome_id,
            )
            if not source:
                return {"status": "not_found"}
            # A recorded verdict must describe terminal work. Broker acceptance cannot
            # attest physical success, even on old rows that predate outcome validation.
            if (
                source["verification_state"] not in {"verified_success", "verified_failure"}
                or source["success"] is not (source["verification_state"] == "verified_success")
                or not source["evidence_snapshot_id"]
                or source["execution_state"] not in {"accepted", "failed"}
                or not source["receipt_id"]
                or source["receipt_status"] != source["execution_state"]
                or (
                    source["success"]
                    and (source["target_type"] != "task" or source["execution_state"] != "accepted")
                )
            ):
                return {"status": "conflict", "reason": "outcome_not_verified"}
            if not has_observation(source["actual"], source["metrics"]):
                return {"status": "conflict", "reason": "independent_observation_required"}
            # Check the stored observation as well as the current selection. If the field
            # changed after verification, a fresh UI read must not relabel the old visit.
            if mismatched_scope(source, _jsonish(source["actual"])) or mismatched_scope(
                source, payload.metadata
            ):
                return {"status": "conflict", "reason": "attribution_scope_mismatch"}
            if source["evidence_snapshot_id"] != payload.evidence_snapshot_id:
                return {"status": "conflict", "reason": "evidence_snapshot_mismatch"}
            expected_label = "success" if source["success"] else "failure"
            if payload.label != expected_label:
                return {"status": "conflict", "reason": "label_outcome_mismatch"}
            if prior:
                if prior["attributed_by"] != attributed_by:
                    return {"status": "conflict", "reason": "idempotency_key_actor_mismatch"}
                return _authoritative_learning_attribution(prior, replay=True)
            attribution_id = (
                "lat_"
                + hashlib.sha256(
                    f"{tenant_id}:{outcome_id}:{payload.model_id}:{payload.feature_set_id or ''}:{payload.idempotency_key}".encode()
                ).hexdigest()[:20]
            )
            row = await conn.fetchrow(
                """INSERT INTO decision_learning_attributions
                   (learning_attribution_id,tenant_id,outcome_id,decision_id,execution_request_id,
                    model_id,feature_set_id,field_id,season_id,crop_id,cultivar_id,
                    agronomic_context_snapshot_id,vegetation_snapshot_id,field_historical_context_snapshot_id,
                    feature_manifest_id,feature_manifest_hash,
                    attribution_method,label,weight,evidence_snapshot_id,
                    metadata,learning_state,idempotency_key,request_hash,attributed_by)
                   VALUES($1,$2::uuid,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13,$14,$15,$16,
                          $17,$18,$19,$20,$21::jsonb,'attributed',$22,$23,$24)
                   ON CONFLICT DO NOTHING RETURNING *""",
                attribution_id,
                tenant_id,
                outcome_id,
                source["decision_id"],
                source["execution_request_id"],
                payload.model_id,
                payload.feature_set_id,
                source["field_id"],
                source["season_id"],
                source["crop_id"],
                source["cultivar_id"],
                source["agronomic_context_snapshot_id"],
                source["vegetation_snapshot_id"],
                source["field_historical_context_snapshot_id"],
                source["feature_manifest_id"],
                source["feature_manifest_hash"],
                payload.attribution_method,
                payload.label,
                payload.weight,
                payload.evidence_snapshot_id,
                _json(payload.metadata),
                payload.idempotency_key,
                request_hash,
                attributed_by,
            )
            if row is None:
                concurrent = await conn.fetchrow(
                    """SELECT * FROM decision_learning_attributions
                        WHERE tenant_id=$1::uuid AND outcome_id=$2 AND model_id=$3
                          AND feature_set_id IS NOT DISTINCT FROM $4""",
                    tenant_id,
                    outcome_id,
                    payload.model_id,
                    payload.feature_set_id,
                )
                if concurrent and concurrent["request_hash"] == request_hash:
                    if concurrent["attributed_by"] != attributed_by:
                        return {"status": "conflict", "reason": "idempotency_key_actor_mismatch"}
                    return _authoritative_learning_attribution(concurrent, replay=True)
                return {"status": "conflict", "reason": "learning_attribution_already_exists"}
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="LEARNING_ATTRIBUTION_CREATED",
                aggregate_type="decision_learning_attributions",
                aggregate_id=attribution_id,
                payload={
                    "outcome_id": outcome_id,
                    "decision_id": source["decision_id"],
                    "execution_request_id": source["execution_request_id"],
                    "model_id": payload.model_id,
                    "feature_set_id": payload.feature_set_id,
                    "field_id": source["field_id"],
                    "season_id": source["season_id"],
                    "crop_id": source["crop_id"],
                    "cultivar_id": source["cultivar_id"],
                    "agronomic_context_snapshot_id": source["agronomic_context_snapshot_id"],
                    "vegetation_snapshot_id": source["vegetation_snapshot_id"],
                    "field_historical_context_snapshot_id": source[
                        "field_historical_context_snapshot_id"
                    ],
                    "feature_manifest_id": source["feature_manifest_id"],
                    "feature_manifest_hash": source["feature_manifest_hash"],
                    "label": payload.label,
                    "learning_state": "attributed",
                },
            )
            return _authoritative_learning_attribution(row, replay=False)
    finally:
        await conn.close()


def _calibration_fingerprint(items: list[dict[str, Any]]) -> str:
    canonical = [
        {
            "learning_attribution_id": item["learning_attribution_id"],
            "outcome_id": item["outcome_id"],
            "decision_id": item["decision_id"],
            "execution_request_id": item["execution_request_id"],
            "label": item["label"],
            "weight": item["weight"],
            "evidence_snapshot_id": item["evidence_snapshot_id"],
            "agronomic_context_snapshot_id": item.get("agronomic_context_snapshot_id"),
            "vegetation_snapshot_id": item.get("vegetation_snapshot_id"),
            "field_historical_context_snapshot_id": item.get(
                "field_historical_context_snapshot_id"
            ),
            "feature_manifest_id": item.get("feature_manifest_id"),
            "feature_manifest_hash": item.get("feature_manifest_hash"),
            "crop_id": item.get("crop_id"),
            "cultivar_id": item.get("cultivar_id"),
            "season_id": item.get("season_id"),
            "verification_state": item["verification_state"],
            "success": item["success"],
        }
        for item in sorted(items, key=lambda x: x["learning_attribution_id"])
    ]
    return hashlib.sha256(
        json.dumps(canonical, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _agronomic_cohort_manifest(items: list[dict[str, Any]]) -> dict[str, int]:
    counts: dict[str, int] = {}
    for item in items:
        key = "|".join(
            str(item.get(name) or "unknown") for name in ("crop_id", "cultivar_id", "season_id")
        )
        counts[key] = counts.get(key, 0) + 1
    return dict(sorted(counts.items()))


def _agronomic_cohort_fingerprint(cohorts: dict[str, int]) -> str:
    return hashlib.sha256(
        json.dumps(cohorts, sort_keys=True, separators=(",", ":")).encode()
    ).hexdigest()


def _cohorts_passthrough(value: Any) -> str:
    """Re-serialize an inherited jsonb cohorts value for the next INSERT.

    asyncpg returns jsonb columns as JSON TEXT; wrapping that text in _json() would
    double-encode it into a JSON *string* ("{}"), which the lineage triggers would
    rightly reject as a cohort substitution. Pass text through, encode objects once.
    """
    if value is None:
        return "{}"
    if isinstance(value, str):
        return value
    return _json(value)


async def build_calibration_dataset(
    *,
    tenant_id: str,
    model_id: str,
    feature_set_id: str | None,
    limit: int,
    include_workflow: bool = False,
    field_id: str | None = None,
    season_id: str | None = None,
) -> dict[str, Any]:
    """WX-11.1: read immutable attribution/outcome lineage into a calibration dataset."""
    conn = await _connect()
    try:
        async with conn.transaction():
            # decision_record/outcome_record are FORCE-RLS on the shared DB (v78) and 037
            # forces attributions too: without the binding this read returns no rows.
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            rows = await conn.fetch(
                """SELECT la.learning_attribution_id,la.outcome_id,la.decision_id,
                          la.execution_request_id,la.model_id,la.feature_set_id,la.label,
                          la.weight,la.evidence_snapshot_id,la.attributed_at,
                          o.verification_state,o.success,o.metrics,o.actual,
                          d.decision_type,d.field_id,d.season_id,d.crop_id,d.cultivar_id,
                          d.agronomic_context_snapshot_id,d.vegetation_snapshot_id,
                          d.field_historical_context_snapshot_id,d.feature_manifest_id,d.feature_manifest_hash,
                          d.confidence,d.created_at AS decision_created_at
                     FROM decision_learning_attributions la
                     JOIN outcome_record o
                       ON o.tenant_id=la.tenant_id AND o.outcome_id=la.outcome_id
                     JOIN decision_record d
                       ON d.tenant_id=la.tenant_id AND d.decision_id=la.decision_id
                     -- Equipment receipts cannot yet bind independent field measurements.
                     JOIN decision_execution_requests er
                       ON er.tenant_id=la.tenant_id AND er.execution_request_id=la.execution_request_id
                      AND er.execution_request_id=o.execution_request_id AND er.decision_id=la.decision_id
                      AND er.target_type='task'
                    WHERE la.tenant_id=$1::uuid AND la.model_id=$2
                      AND la.feature_set_id IS NOT DISTINCT FROM $3
                      AND la.learning_state='attributed'
                      AND o.verification_state IN ('verified_success','verified_failure')
                      AND d.agronomic_context_snapshot_id IS NOT NULL
                      AND d.vegetation_snapshot_id IS NOT NULL
                      AND d.field_historical_context_snapshot_id IS NOT NULL
                      AND d.feature_manifest_id IS NOT NULL
                      AND d.feature_manifest_hash IS NOT NULL
                      AND d.season_id IS NOT NULL
                      AND d.crop_id IS NOT NULL
                      AND d.cultivar_id IS NOT NULL
                      AND ($4::text IS NULL OR d.field_id=$4)
                      AND ($5::text IS NULL OR d.season_id=$5)
                    ORDER BY la.attributed_at DESC,la.learning_attribution_id DESC
                    LIMIT $6""",
                tenant_id,
                model_id,
                feature_set_id,
                field_id,
                season_id,
                limit,
            )
            workflow = {}
            if include_workflow and field_id is None and season_id is None:
                from model_governance import model_history, owner_release

                manifest = owner_release(tenant_id, model_id, feature_set_id)
                workflow = {
                    "model_history": await model_history(conn, tenant_id, model_id, feature_set_id),
                    "owner_release": manifest.public() if manifest else None,
                }
        items = []
        success_weight = 0.0
        total_weight = 0.0
        for row in rows:
            weight = float(row["weight"])
            total_weight += weight
            if row["success"]:
                success_weight += weight
            items.append(
                {
                    "learning_attribution_id": row["learning_attribution_id"],
                    "outcome_id": row["outcome_id"],
                    "decision_id": row["decision_id"],
                    "execution_request_id": row["execution_request_id"],
                    "model_id": row["model_id"],
                    "feature_set_id": row["feature_set_id"],
                    "label": row["label"],
                    "weight": weight,
                    "evidence_snapshot_id": row["evidence_snapshot_id"],
                    "verification_state": row["verification_state"],
                    "success": bool(row["success"]),
                    "metrics": row["metrics"] or {},
                    "actual": row["actual"] or {},
                    "decision_type": row["decision_type"],
                    "field_id": row["field_id"],
                    "season_id": row["season_id"],
                    "crop_id": row["crop_id"],
                    "cultivar_id": row["cultivar_id"],
                    "agronomic_context_snapshot_id": row["agronomic_context_snapshot_id"],
                    "vegetation_snapshot_id": row["vegetation_snapshot_id"],
                    "field_historical_context_snapshot_id": row[
                        "field_historical_context_snapshot_id"
                    ],
                    "feature_manifest_id": row["feature_manifest_id"],
                    "feature_manifest_hash": row["feature_manifest_hash"],
                    "confidence": float(row["confidence"])
                    if row["confidence"] is not None
                    else None,
                    "decision_created_at": row["decision_created_at"].isoformat()
                    if hasattr(row["decision_created_at"], "isoformat")
                    else row["decision_created_at"],
                    "attributed_at": row["attributed_at"].isoformat()
                    if hasattr(row["attributed_at"], "isoformat")
                    else row["attributed_at"],
                }
            )
        cohort_counts = _agronomic_cohort_manifest(items)
        by_decision_type: dict[str, dict[str, Any]] = {}
        for item in items:
            key = str(item.get("decision_type") or "unknown")
            bucket = by_decision_type.setdefault(
                key, {"verified_success": 0, "verified_failure": 0, "sample": 0}
            )
            bucket["sample"] += 1
            if item.get("verification_state") == "verified_success":
                bucket["verified_success"] += 1
            elif item.get("verification_state") == "verified_failure":
                bucket["verified_failure"] += 1

        return {
            "authoritative": True,
            "persisted": True,
            "read_only": True,
            "model_id": model_id,
            "feature_set_id": feature_set_id,
            "field_id": field_id,
            "season_id": season_id,
            "count": len(items),
            "weighted_success_rate": (success_weight / total_weight) if total_weight else None,
            "dataset_fingerprint": _calibration_fingerprint(items),
            "agronomic_cohorts": cohort_counts,
            "agronomic_cohort_fingerprint": _agronomic_cohort_fingerprint(cohort_counts),
            "by_decision_type": by_decision_type,
            "items": items,
            **workflow,
        }
    finally:
        await conn.close()


def _model_evaluation_hash(payload: Any) -> str:
    blob = json.dumps(
        {
            "model_id": payload.model_id,
            "feature_set_id": payload.feature_set_id,
            "dataset_fingerprint": payload.dataset_fingerprint,
            "dataset_count": payload.dataset_count,
            "evaluator_version": payload.evaluator_version,
            "baseline_metrics": payload.baseline_metrics,
            "candidate_metrics": payload.candidate_metrics,
            "candidate_artifact_uri": payload.candidate_artifact_uri,
            "candidate_artifact_digest": payload.candidate_artifact_digest.lower(),
            "artifact_format": payload.artifact_format,
            "metadata": payload.metadata,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def _authoritative_model_evaluation(row: Any, *, replay: bool) -> dict[str, Any]:
    ts = row["evaluated_at"]
    return {
        "status": "ok",
        "replay": replay,
        "authoritative": True,
        "persisted": True,
        "evaluation_run_id": row["evaluation_run_id"],
        "model_id": row["model_id"],
        "feature_set_id": row["feature_set_id"],
        "dataset_fingerprint": row["dataset_fingerprint"],
        "dataset_count": row["dataset_count"],
        "evaluator_version": row["evaluator_version"],
        "baseline_metrics": row["baseline_metrics"],
        "candidate_metrics": row["candidate_metrics"],
        "candidate_artifact_uri": row["candidate_artifact_uri"],
        "candidate_artifact_digest": row["candidate_artifact_digest"],
        "artifact_format": row["artifact_format"],
        "evaluation_state": row["evaluation_state"],
        "agronomic_cohorts": row["agronomic_cohorts"],
        "agronomic_cohort_fingerprint": row["agronomic_cohort_fingerprint"],
        "evaluated_by": row["evaluated_by"],
        "evaluated_at": ts.isoformat() if hasattr(ts, "isoformat") else ts,
    }


async def create_model_evaluation_run(
    *, tenant_id: str, evaluated_by: str, payload: Any
) -> dict[str, Any]:
    """WX-11.2: persist evaluation evidence; never train or promote a model."""
    request_hash = _model_evaluation_hash(payload)
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            prior = await conn.fetchrow(
                "SELECT * FROM decision_model_evaluation_runs WHERE tenant_id=$1::uuid AND idempotency_key=$2",
                tenant_id,
                payload.idempotency_key,
            )
            if prior:
                if prior["request_hash"] != request_hash or prior["evaluated_by"] != evaluated_by:
                    return {"status": "conflict", "reason": "idempotency_key_payload_mismatch"}
                return _authoritative_model_evaluation(prior, replay=True)
            rows = await conn.fetch(
                """SELECT la.learning_attribution_id,la.outcome_id,la.decision_id,la.execution_request_id,
                          la.label,la.weight,la.evidence_snapshot_id,o.verification_state,o.success,
                          d.agronomic_context_snapshot_id,d.vegetation_snapshot_id,
                          d.field_historical_context_snapshot_id,d.feature_manifest_id,d.feature_manifest_hash,
                          d.crop_id,d.cultivar_id,d.season_id
                     FROM decision_learning_attributions la
                     JOIN outcome_record o ON o.tenant_id=la.tenant_id AND o.outcome_id=la.outcome_id
                     JOIN decision_record d ON d.tenant_id=la.tenant_id AND d.decision_id=la.decision_id
                     -- Equipment receipts cannot yet bind independent field measurements.
                     JOIN decision_execution_requests er
                       ON er.tenant_id=la.tenant_id AND er.execution_request_id=la.execution_request_id
                      AND er.execution_request_id=o.execution_request_id AND er.decision_id=la.decision_id
                      AND er.target_type='task'
                    WHERE la.tenant_id=$1::uuid AND la.model_id=$2
                      AND la.feature_set_id IS NOT DISTINCT FROM $3
                      AND la.learning_state='attributed'
                      AND o.verification_state IN ('verified_success','verified_failure')
                      AND d.agronomic_context_snapshot_id IS NOT NULL
                      AND d.vegetation_snapshot_id IS NOT NULL
                      AND d.field_historical_context_snapshot_id IS NOT NULL
                      AND d.feature_manifest_id IS NOT NULL
                      AND d.feature_manifest_hash IS NOT NULL
                      AND d.crop_id IS NOT NULL AND d.cultivar_id IS NOT NULL AND d.season_id IS NOT NULL""",
                tenant_id,
                payload.model_id,
                payload.feature_set_id,
            )
            fingerprint_items = [
                {
                    "learning_attribution_id": r["learning_attribution_id"],
                    "outcome_id": r["outcome_id"],
                    "decision_id": r["decision_id"],
                    "execution_request_id": r["execution_request_id"],
                    "label": r["label"],
                    "weight": float(r["weight"]),
                    "evidence_snapshot_id": r["evidence_snapshot_id"],
                    "agronomic_context_snapshot_id": r["agronomic_context_snapshot_id"],
                    "vegetation_snapshot_id": r["vegetation_snapshot_id"],
                    "field_historical_context_snapshot_id": r[
                        "field_historical_context_snapshot_id"
                    ],
                    "feature_manifest_id": r["feature_manifest_id"],
                    "feature_manifest_hash": r["feature_manifest_hash"],
                    "crop_id": r["crop_id"],
                    "cultivar_id": r["cultivar_id"],
                    "season_id": r["season_id"],
                    "verification_state": r["verification_state"],
                    "success": bool(r["success"]),
                }
                for r in rows
            ]
            if len(fingerprint_items) != payload.dataset_count:
                return {"status": "conflict", "reason": "dataset_count_mismatch"}
            if _calibration_fingerprint(fingerprint_items) != payload.dataset_fingerprint:
                return {"status": "conflict", "reason": "dataset_fingerprint_mismatch"}
            agronomic_cohorts = _agronomic_cohort_manifest(fingerprint_items)
            agronomic_cohort_fingerprint = _agronomic_cohort_fingerprint(agronomic_cohorts)
            run_id = (
                "eval_"
                + hashlib.sha256(
                    f"{tenant_id}:{payload.model_id}:{payload.idempotency_key}".encode()
                ).hexdigest()[:20]
            )
            row = await conn.fetchrow(
                """INSERT INTO decision_model_evaluation_runs (evaluation_run_id,tenant_id,model_id,feature_set_id,dataset_fingerprint,dataset_count,evaluator_version,baseline_metrics,candidate_metrics,candidate_artifact_uri,candidate_artifact_digest,artifact_format,evaluation_state,agronomic_cohorts,agronomic_cohort_fingerprint,idempotency_key,request_hash,evaluated_by,metadata) VALUES($1,$2::uuid,$3,$4,$5,$6,$7,$8::jsonb,$9::jsonb,$10,$11,$12,'evaluated',$13::jsonb,$14,$15,$16,$17,$18::jsonb) ON CONFLICT DO NOTHING RETURNING *""",
                run_id,
                tenant_id,
                payload.model_id,
                payload.feature_set_id,
                payload.dataset_fingerprint,
                payload.dataset_count,
                payload.evaluator_version,
                _json(payload.baseline_metrics),
                _json(payload.candidate_metrics),
                payload.candidate_artifact_uri,
                payload.candidate_artifact_digest.lower(),
                payload.artifact_format,
                _json(agronomic_cohorts),
                agronomic_cohort_fingerprint,
                payload.idempotency_key,
                request_hash,
                evaluated_by,
                _json(payload.metadata),
            )
            if row is None:
                return {"status": "conflict", "reason": "evaluation_or_artifact_already_exists"}
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="MODEL_EVALUATION_RUN_CREATED",
                aggregate_type="decision_model_evaluation_runs",
                aggregate_id=run_id,
                payload={
                    "model_id": payload.model_id,
                    "feature_set_id": payload.feature_set_id,
                    "dataset_fingerprint": payload.dataset_fingerprint,
                    "candidate_artifact_digest": payload.candidate_artifact_digest.lower(),
                    "evaluation_state": "evaluated",
                    "agronomic_cohorts": agronomic_cohorts,
                    "agronomic_cohort_fingerprint": agronomic_cohort_fingerprint,
                },
            )
            return _authoritative_model_evaluation(row, replay=False)
    finally:
        await conn.close()


def _promotion_decision_hash(payload: Any) -> str:
    blob = json.dumps(
        {
            "evaluation_run_id": payload.evaluation_run_id,
            "policy_version": payload.policy_version,
            "primary_metric": payload.primary_metric,
            "min_improvement": payload.min_improvement,
            "lower_is_better": payload.lower_is_better,
            "max_regression": payload.max_regression,
            "guardrail_metrics": _guardrail_hash_repr(payload.guardrail_metrics),
            "metadata": payload.metadata,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(blob.encode()).hexdigest()


# Guardrail metrics named only by string get their direction from the name: any of these
# tokens (split on non-alphanumerics, e.g. "yield_rmse") marks an error metric where lower is
# better. Every other plain name is higher-is-better. A spec entry
# {"metric": ..., "lower_is_better": bool} states the direction explicitly.
_LOWER_IS_BETTER_METRIC_TOKENS = frozenset(
    {
        "mae",
        "mse",
        "rmse",
        "msle",
        "rmsle",
        "mape",
        "smape",
        "fnr",
        "fpr",
        "error",
        "loss",
        "logloss",
        "brier",
    }
)


def _metric_lower_is_better_by_name(name: str) -> bool:
    tokens = re.split(r"[^a-z0-9]+", name.lower())
    return any(token in _LOWER_IS_BETTER_METRIC_TOKENS for token in tokens)


def _normalize_guardrails(entries: Any) -> dict[str, bool] | None:
    """Map each guardrail metric to its lower_is_better direction.

    Returns None (fail closed) for a malformed entry, a non-boolean direction, or the same
    metric listed with two different directions.
    """
    if entries is None:
        return {}
    if isinstance(entries, (str, bytes, dict)) or not isinstance(entries, (list, tuple, set)):
        return None
    out: dict[str, bool] = {}
    for entry in entries:
        if isinstance(entry, str):
            name: Any = entry
            lower_is_better: Any = None
        else:
            spec = entry.model_dump() if hasattr(entry, "model_dump") else entry
            if not isinstance(spec, dict):
                return None
            name = spec.get("metric")
            lower_is_better = spec.get("lower_is_better")
        if not isinstance(name, str) or not name.strip():
            return None
        if lower_is_better is None:
            lower_is_better = _metric_lower_is_better_by_name(name)
        if not isinstance(lower_is_better, bool):
            return None
        if out.get(name, lower_is_better) is not lower_is_better:
            return None
        out[name] = lower_is_better
    return out


def _guardrail_hash_repr(entries: Any) -> Any:
    # Plain-name lists keep their historical hash input so existing idempotency keys replay.
    if isinstance(entries, (list, tuple, set)) and all(isinstance(e, str) for e in entries):
        return sorted(set(entries))
    normalized = _normalize_guardrails(entries)
    if normalized is None:
        return None
    return [{"metric": k, "lower_is_better": v} for k, v in sorted(normalized.items())]


def _metric_number(metrics: dict[str, Any], name: str) -> float | None:
    value = (metrics or {}).get(name)
    if isinstance(value, bool) or not isinstance(value, (int, float)):
        return None
    value = float(value)
    return value if value == value and value not in (float("inf"), float("-inf")) else None


def _authoritative_promotion_decision(row: Any, *, replay: bool) -> dict[str, Any]:
    ts = row["decided_at"]
    return {
        "status": "ok",
        "replay": replay,
        "authoritative": True,
        "persisted": True,
        "promotion_decision_id": row["promotion_decision_id"],
        "evaluation_run_id": row["evaluation_run_id"],
        "model_id": row["model_id"],
        "feature_set_id": row["feature_set_id"],
        "policy_version": row["policy_version"],
        "policy_snapshot": row["policy_snapshot"],
        "metric_deltas": row["metric_deltas"],
        "decision_state": row["decision_state"],
        "decision_reason": row["decision_reason"],
        "candidate_artifact_uri": row["candidate_artifact_uri"],
        "candidate_artifact_digest": row["candidate_artifact_digest"],
        "agronomic_cohorts": row["agronomic_cohorts"],
        "agronomic_cohort_fingerprint": row["agronomic_cohort_fingerprint"],
        "decided_by": row["decided_by"],
        "decided_at": ts.isoformat() if hasattr(ts, "isoformat") else ts,
    }


async def create_model_promotion_decision(
    *, tenant_id: str, decided_by: str, payload: Any
) -> dict[str, Any]:
    """WX-11.3: deterministic policy evaluation; no active-model mutation."""
    min_improvement = payload.min_improvement
    if (
        isinstance(min_improvement, bool)
        or not isinstance(min_improvement, (int, float))
        or not math.isfinite(min_improvement)
        or min_improvement < 0
    ):
        return {"status": "conflict", "reason": "min_improvement_must_be_non_negative"}
    max_regression = payload.max_regression
    if (
        isinstance(max_regression, bool)
        or not isinstance(max_regression, (int, float))
        or not math.isfinite(max_regression)
        or max_regression < 0
    ):
        return {"status": "conflict", "reason": "max_regression_must_be_non_negative"}
    guardrails = _normalize_guardrails(payload.guardrail_metrics)
    if guardrails is None:
        return {"status": "conflict", "reason": "guardrail_metrics_invalid"}
    request_hash = _promotion_decision_hash(payload)
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            prior = await conn.fetchrow(
                "SELECT * FROM decision_model_promotion_decisions WHERE tenant_id=$1::uuid AND idempotency_key=$2",
                tenant_id,
                payload.idempotency_key,
            )
            if prior:
                if prior["request_hash"] != request_hash or prior["decided_by"] != decided_by:
                    return {"status": "conflict", "reason": "idempotency_key_payload_mismatch"}
                return _authoritative_promotion_decision(prior, replay=True)
            evaluation = await conn.fetchrow(
                "SELECT * FROM decision_model_evaluation_runs WHERE tenant_id=$1::uuid AND evaluation_run_id=$2 AND evaluation_state='evaluated' FOR SHARE",
                tenant_id,
                payload.evaluation_run_id,
            )
            if not evaluation:
                return {"status": "not_found"}
            expected_digest = payload.metadata.get("expected_candidate_digest")
            if (
                expected_digest is not None
                and expected_digest != evaluation["candidate_artifact_digest"]
            ):
                return {"status": "conflict", "reason": "candidate_artifact_changed"}

            from model_governance import owner_release

            release = owner_release(tenant_id, evaluation["model_id"], evaluation["feature_set_id"])
            if not release or not release.matches(evaluation):
                return {"status": "conflict", "reason": "owner_evaluation_required"}
            if any(
                getattr(payload, key) != value for key, value in release.policy.model_dump().items()
            ):
                return {"status": "conflict", "reason": "owner_policy_mismatch"}
            baseline = dict(_jsonish(evaluation["baseline_metrics"]) or {})
            candidate = dict(_jsonish(evaluation["candidate_metrics"]) or {})
            primary_base = _metric_number(baseline, payload.primary_metric)
            primary_candidate = _metric_number(candidate, payload.primary_metric)
            if primary_base is None or primary_candidate is None:
                return {"status": "conflict", "reason": "primary_metric_missing_or_non_numeric"}
            signed_delta = (
                (primary_base - primary_candidate)
                if payload.lower_is_better
                else (primary_candidate - primary_base)
            )
            deltas: dict[str, float] = {payload.primary_metric: signed_delta}
            failed_guardrails: list[str] = []
            for metric, guardrail_lower_is_better in sorted(guardrails.items()):
                base = _metric_number(baseline, metric)
                cand = _metric_number(candidate, metric)
                if base is None or cand is None:
                    failed_guardrails.append(f"{metric}:missing")
                    continue
                # Signed so that a worse candidate is always negative, whatever the direction.
                delta = (base - cand) if guardrail_lower_is_better else (cand - base)
                deltas[metric] = delta
                if delta < -payload.max_regression:
                    failed_guardrails.append(metric)
            eligible = signed_delta >= payload.min_improvement and not failed_guardrails
            state = "promotion_eligible" if eligible else "promotion_rejected"
            reason = (
                "policy_thresholds_satisfied"
                if eligible
                else (
                    "primary_metric_below_threshold"
                    if signed_delta < payload.min_improvement
                    else "guardrail_regression"
                )
            )
            policy_snapshot = {
                "release_fingerprint": release.fingerprint(),
                "primary_metric": payload.primary_metric,
                "min_improvement": payload.min_improvement,
                "lower_is_better": payload.lower_is_better,
                "max_regression": payload.max_regression,
                "guardrail_metrics": sorted(guardrails),
                "guardrail_directions": dict(sorted(guardrails.items())),
                "failed_guardrails": failed_guardrails,
            }
            decision_id = (
                "promo_"
                + hashlib.sha256(
                    f"{tenant_id}:{payload.evaluation_run_id}:{payload.idempotency_key}".encode()
                ).hexdigest()[:20]
            )
            row = await conn.fetchrow(
                """INSERT INTO decision_model_promotion_decisions
                (promotion_decision_id,tenant_id,evaluation_run_id,model_id,feature_set_id,policy_version,
                 policy_snapshot,metric_deltas,decision_state,decision_reason,candidate_artifact_uri,
                 candidate_artifact_digest,agronomic_cohorts,agronomic_cohort_fingerprint,
                 idempotency_key,request_hash,decided_by,metadata)
                VALUES($1,$2::uuid,$3,$4,$5,$6,$7::jsonb,$8::jsonb,$9,$10,$11,$12,$13::jsonb,$14,$15,$16,$17,$18::jsonb)
                ON CONFLICT DO NOTHING RETURNING *""",
                decision_id,
                tenant_id,
                payload.evaluation_run_id,
                evaluation["model_id"],
                evaluation["feature_set_id"],
                payload.policy_version,
                _json(policy_snapshot),
                _json(deltas),
                state,
                reason,
                evaluation["candidate_artifact_uri"],
                evaluation["candidate_artifact_digest"],
                _cohorts_passthrough(evaluation["agronomic_cohorts"]),
                evaluation["agronomic_cohort_fingerprint"],
                payload.idempotency_key,
                request_hash,
                decided_by,
                _json(payload.metadata),
            )
            if row is None:
                return {"status": "conflict", "reason": "promotion_decision_already_exists"}
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="MODEL_PROMOTION_DECISION_CREATED",
                aggregate_type="decision_model_promotion_decisions",
                aggregate_id=decision_id,
                payload={
                    "evaluation_run_id": payload.evaluation_run_id,
                    "model_id": evaluation["model_id"],
                    "decision_state": state,
                    "policy_version": payload.policy_version,
                    "candidate_artifact_digest": evaluation["candidate_artifact_digest"],
                    "agronomic_cohort_fingerprint": evaluation["agronomic_cohort_fingerprint"],
                },
            )
            return _authoritative_promotion_decision(row, replay=False)
    finally:
        await conn.close()


def _model_activation_request_hash(payload: Any) -> str:
    blob = json.dumps(
        {
            "promotion_decision_id": payload.promotion_decision_id,
            "target_environment": payload.target_environment,
            "metadata": payload.metadata,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def _authoritative_activation_request(row: Any, *, replay: bool) -> dict[str, Any]:
    ts = row["requested_at"]
    return {
        "status": "ok",
        "replay": replay,
        "authoritative": True,
        "persisted": True,
        "activation_request_id": row["activation_request_id"],
        "promotion_decision_id": row["promotion_decision_id"],
        "evaluation_run_id": row["evaluation_run_id"],
        "model_id": row["model_id"],
        "feature_set_id": row["feature_set_id"],
        "candidate_artifact_uri": row["candidate_artifact_uri"],
        "candidate_artifact_digest": row["candidate_artifact_digest"],
        "target_environment": row["target_environment"],
        "requested_state": row["requested_state"],
        "agronomic_cohorts": row["agronomic_cohorts"],
        "agronomic_cohort_fingerprint": row["agronomic_cohort_fingerprint"],
        "requested_by": row["requested_by"],
        "requested_at": ts.isoformat() if hasattr(ts, "isoformat") else ts,
    }


async def create_model_activation_request(
    *, tenant_id: str, requested_by: str, payload: Any
) -> dict[str, Any]:
    """WX-11.4: create a reviewable activation request; never mutate registry state."""
    request_hash = _model_activation_request_hash(payload)
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            prior = await conn.fetchrow(
                "SELECT * FROM decision_model_activation_requests WHERE tenant_id=$1::uuid AND idempotency_key=$2",
                tenant_id,
                payload.idempotency_key,
            )
            if prior:
                if prior["request_hash"] != request_hash or prior["requested_by"] != requested_by:
                    return {"status": "conflict", "reason": "idempotency_key_payload_mismatch"}
                return _authoritative_activation_request(prior, replay=True)
            promotion = await conn.fetchrow(
                """SELECT * FROM decision_model_promotion_decisions
                   WHERE tenant_id=$1::uuid AND promotion_decision_id=$2 FOR SHARE""",
                tenant_id,
                payload.promotion_decision_id,
            )
            if not promotion:
                return {"status": "not_found"}
            expected_digest = payload.metadata.get("expected_candidate_digest")
            if (
                expected_digest is not None
                and expected_digest != promotion["candidate_artifact_digest"]
            ):
                return {"status": "conflict", "reason": "candidate_artifact_changed"}
            if promotion["decision_state"] != "promotion_eligible":
                return {"status": "conflict", "reason": "promotion_decision_not_eligible"}
            from model_governance import approved_release

            release = await approved_release(conn, tenant_id, promotion)
            if not release or release.target_environment != payload.target_environment:
                return {"status": "conflict", "reason": "owner_activation_policy_required"}
            activation_request_id = (
                "activate_"
                + hashlib.sha256(
                    f"{tenant_id}:{payload.promotion_decision_id}:{payload.target_environment}:{payload.idempotency_key}".encode()
                ).hexdigest()[:20]
            )
            row = await conn.fetchrow(
                """INSERT INTO decision_model_activation_requests
                (activation_request_id,tenant_id,promotion_decision_id,evaluation_run_id,model_id,feature_set_id,
                 candidate_artifact_uri,candidate_artifact_digest,target_environment,requested_state,
                 agronomic_cohorts,agronomic_cohort_fingerprint,requested_by,idempotency_key,request_hash,metadata)
                VALUES($1,$2::uuid,$3,$4,$5,$6,$7,$8,$9,'pending_activation_approval',$10::jsonb,$11,$12,$13,$14,$15::jsonb)
                ON CONFLICT DO NOTHING RETURNING *""",
                activation_request_id,
                tenant_id,
                payload.promotion_decision_id,
                promotion["evaluation_run_id"],
                promotion["model_id"],
                promotion["feature_set_id"],
                promotion["candidate_artifact_uri"],
                promotion["candidate_artifact_digest"],
                payload.target_environment,
                _cohorts_passthrough(promotion["agronomic_cohorts"]),
                promotion["agronomic_cohort_fingerprint"],
                requested_by,
                payload.idempotency_key,
                request_hash,
                _json(payload.metadata),
            )
            if row is None:
                return {"status": "conflict", "reason": "activation_request_already_exists"}
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="MODEL_ACTIVATION_REQUEST_CREATED",
                aggregate_type="decision_model_activation_requests",
                aggregate_id=activation_request_id,
                payload={
                    "promotion_decision_id": payload.promotion_decision_id,
                    "model_id": promotion["model_id"],
                    "target_environment": payload.target_environment,
                    "requested_state": "pending_activation_approval",
                    "candidate_artifact_digest": promotion["candidate_artifact_digest"],
                    "agronomic_cohort_fingerprint": promotion["agronomic_cohort_fingerprint"],
                },
            )
            return _authoritative_activation_request(row, replay=False)
    finally:
        await conn.close()


def _model_activation_review_hash(payload: Any) -> str:
    blob = json.dumps(
        {
            "review_decision": payload.review_decision,
            "review_reason": payload.review_reason,
            "registry_alias": payload.registry_alias,
            "previous_artifact_uri": payload.previous_artifact_uri,
            "previous_artifact_digest": payload.previous_artifact_digest.lower()
            if payload.previous_artifact_digest
            else None,
            "metadata": payload.metadata,
        },
        sort_keys=True,
        separators=(",", ":"),
        default=str,
    )
    return hashlib.sha256(blob.encode()).hexdigest()


def _authoritative_activation_review(
    review: Any, command: Any | None, *, replay: bool
) -> dict[str, Any]:
    reviewed_at = review["reviewed_at"]
    result = {
        "status": "ok",
        "replay": replay,
        "authoritative": True,
        "persisted": True,
        "activation_review_id": review["activation_review_id"],
        "activation_request_id": review["activation_request_id"],
        "review_decision": review["review_decision"],
        "review_reason": review["review_reason"],
        "registry_alias": review["registry_alias"],
        "previous_artifact_uri": review["previous_artifact_uri"],
        "previous_artifact_digest": review["previous_artifact_digest"],
        "reviewed_by": review["reviewed_by"],
        "reviewed_at": reviewed_at.isoformat()
        if hasattr(reviewed_at, "isoformat")
        else reviewed_at,
        "activation_command": None,
    }
    if command:
        created_at = command["created_at"]
        result["activation_command"] = {
            "activation_command_id": command["activation_command_id"],
            "command_state": command["command_state"],
            "model_id": command["model_id"],
            "feature_set_id": command["feature_set_id"],
            "target_environment": command["target_environment"],
            "registry_alias": command["registry_alias"],
            "candidate_artifact_uri": command["candidate_artifact_uri"],
            "candidate_artifact_digest": command["candidate_artifact_digest"],
            "previous_artifact_uri": command["previous_artifact_uri"],
            "previous_artifact_digest": command["previous_artifact_digest"],
            "created_at": created_at.isoformat()
            if hasattr(created_at, "isoformat")
            else created_at,
        }
    return result


async def review_model_activation_request(
    *, tenant_id: str, activation_request_id: str, reviewed_by: str, payload: Any
) -> dict[str, Any]:
    """WX-11.5: immutable review; approval queues one registry command with rollback pointer."""
    request_hash = _model_activation_review_hash(payload)
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            prior = await conn.fetchrow(
                "SELECT * FROM decision_model_activation_reviews WHERE tenant_id=$1::uuid AND idempotency_key=$2",
                tenant_id,
                payload.idempotency_key,
            )
            if prior:
                if (
                    prior["request_hash"] != request_hash
                    or prior["activation_request_id"] != activation_request_id
                    or prior["reviewed_by"] != reviewed_by
                ):
                    return {"status": "conflict", "reason": "idempotency_key_payload_mismatch"}
                command = await conn.fetchrow(
                    "SELECT * FROM decision_model_registry_activation_commands WHERE tenant_id=$1::uuid AND activation_review_id=$2",
                    tenant_id,
                    prior["activation_review_id"],
                )
                return _authoritative_activation_review(prior, command, replay=True)
            request = await conn.fetchrow(
                "SELECT * FROM decision_model_activation_requests WHERE tenant_id=$1::uuid AND activation_request_id=$2 FOR UPDATE",
                tenant_id,
                activation_request_id,
            )
            if not request:
                return {"status": "not_found"}
            expected_digest = payload.metadata.get("expected_candidate_digest")
            if (
                expected_digest is not None
                and expected_digest != request["candidate_artifact_digest"]
            ):
                return {"status": "conflict", "reason": "candidate_artifact_changed"}
            if (
                expected_digest is not None
                and payload.review_decision == "approved"
                and expected_digest == str(payload.previous_artifact_digest).lower()
            ):
                return {"status": "conflict", "reason": "rollback_artifact_is_candidate"}
            target = payload.metadata.get("expected_target_environment")
            if target is not None and target != request["target_environment"]:
                return {"status": "conflict", "reason": "activation_target_changed"}
            # Approval always requires an independent reviewer. The same applies
            # to any digest-bound review and to farms enforcing separation of duties.
            if (
                payload.review_decision == "approved"
                or expected_digest is not None
                or separation_of_duties_required()
            ) and same_actor(request["requested_by"], reviewed_by):
                return {"status": "forbidden", "reason": "separation_of_duties_violation"}
            if payload.review_decision == "approved":
                from model_governance import approved_release

                promotion = await conn.fetchrow(
                    "SELECT * FROM decision_model_promotion_decisions "
                    "WHERE tenant_id=$1::uuid AND promotion_decision_id=$2",
                    tenant_id,
                    request["promotion_decision_id"],
                )
                release = await approved_release(conn, tenant_id, promotion) if promotion else None
                if not release or (
                    request["target_environment"] != release.target_environment
                    or request["candidate_artifact_digest"]
                    != release.evaluation.candidate_artifact_digest
                    or payload.registry_alias != release.registry_alias
                    or payload.previous_artifact_uri != release.previous_artifact_uri
                    or payload.previous_artifact_digest != release.previous_artifact_digest
                ):
                    return {"status": "conflict", "reason": "owner_activation_policy_mismatch"}
            existing = await conn.fetchrow(
                "SELECT * FROM decision_model_activation_reviews WHERE tenant_id=$1::uuid AND activation_request_id=$2",
                tenant_id,
                activation_request_id,
            )
            if existing:
                return {"status": "conflict", "reason": "activation_request_already_reviewed"}
            review_id = (
                "actreview_"
                + hashlib.sha256(
                    f"{tenant_id}:{activation_request_id}:{payload.idempotency_key}".encode()
                ).hexdigest()[:20]
            )
            review = await conn.fetchrow(
                """INSERT INTO decision_model_activation_reviews
                (activation_review_id,tenant_id,activation_request_id,review_decision,review_reason,registry_alias,
                 previous_artifact_uri,previous_artifact_digest,agronomic_cohorts,agronomic_cohort_fingerprint,
                 reviewed_by,idempotency_key,request_hash,metadata)
                VALUES($1,$2::uuid,$3,$4,$5,$6,$7,$8,$9::jsonb,$10,$11,$12,$13,$14::jsonb)
                ON CONFLICT DO NOTHING RETURNING *""",
                review_id,
                tenant_id,
                activation_request_id,
                payload.review_decision,
                payload.review_reason,
                payload.registry_alias,
                payload.previous_artifact_uri,
                payload.previous_artifact_digest.lower()
                if payload.previous_artifact_digest
                else None,
                _cohorts_passthrough(request["agronomic_cohorts"]),
                request["agronomic_cohort_fingerprint"],
                reviewed_by,
                payload.idempotency_key,
                request_hash,
                _json(payload.metadata),
            )
            if review is None:
                return {"status": "conflict", "reason": "activation_review_conflict"}
            command = None
            if payload.review_decision == "approved":
                command_id = (
                    "actcmd_" + hashlib.sha256(f"{tenant_id}:{review_id}".encode()).hexdigest()[:20]
                )
                command = await conn.fetchrow(
                    """INSERT INTO decision_model_registry_activation_commands
                    (activation_command_id,tenant_id,activation_review_id,activation_request_id,model_id,feature_set_id,
                     target_environment,registry_alias,candidate_artifact_uri,candidate_artifact_digest,
                     previous_artifact_uri,previous_artifact_digest,agronomic_cohorts,agronomic_cohort_fingerprint,created_by,metadata)
                    VALUES($1,$2::uuid,$3,$4,$5,$6,$7,$8,$9,$10,$11,$12,$13::jsonb,$14,$15,$16::jsonb) RETURNING *""",
                    command_id,
                    tenant_id,
                    review_id,
                    activation_request_id,
                    request["model_id"],
                    request["feature_set_id"],
                    request["target_environment"],
                    payload.registry_alias,
                    request["candidate_artifact_uri"],
                    request["candidate_artifact_digest"],
                    payload.previous_artifact_uri,
                    payload.previous_artifact_digest.lower(),
                    _cohorts_passthrough(request["agronomic_cohorts"]),
                    request["agronomic_cohort_fingerprint"],
                    reviewed_by,
                    _json(payload.metadata),
                )
                await emit_outbox_event(
                    conn,
                    tenant_id=tenant_id,
                    event_type="MODEL_REGISTRY_ACTIVATION_COMMAND_CREATED",
                    aggregate_type="decision_model_registry_activation_commands",
                    aggregate_id=command_id,
                    payload={
                        "activation_request_id": activation_request_id,
                        "model_id": request["model_id"],
                        "target_environment": request["target_environment"],
                        "registry_alias": payload.registry_alias,
                        "candidate_artifact_digest": request["candidate_artifact_digest"],
                        "previous_artifact_digest": payload.previous_artifact_digest.lower(),
                    },
                )
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="MODEL_ACTIVATION_REQUEST_REVIEWED",
                aggregate_type="decision_model_activation_reviews",
                aggregate_id=review_id,
                payload={
                    "activation_request_id": activation_request_id,
                    "review_decision": payload.review_decision,
                    "activation_command_id": command["activation_command_id"] if command else None,
                },
            )
            return _authoritative_activation_review(review, command, replay=False)
    finally:
        await conn.close()


# WX-11.6 registry adapter boundary -------------------------------------------------
def _wx116_hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


def _authoritative_registry_claim(row: Any, *, kind: str, replay: bool) -> dict[str, Any]:
    return {
        "status": "ok",
        "replay": replay,
        "authoritative": True,
        "persisted": True,
        "tenant_id": str(row["tenant_id"]),
        f"{kind}_claim_id": row[f"{kind}_claim_id"],
        f"{kind}_command_id": row[f"{kind}_command_id"],
        "adapter_id": row["adapter_id"],
        "claim_state": "claimed",
    }


async def claim_model_registry_activation_command(
    *, tenant_id: str, command_id: str, adapter_id: str, delivery_token: str
) -> dict[str, Any]:
    conn = await _connect()
    token_hash = hashlib.sha256(delivery_token.encode()).hexdigest()

    async def find_replay() -> dict[str, Any] | None:
        prior = await conn.fetchrow(
            "SELECT * FROM decision_model_registry_activation_claims WHERE tenant_id=$1::uuid AND activation_command_id=$2",
            tenant_id,
            command_id,
        )
        if prior is None:
            return None
        if prior["adapter_id"] != adapter_id or prior["delivery_token_hash"] != token_hash:
            return {"status": "conflict", "reason": "activation_command_claimed_by_another_adapter"}
        return _authoritative_registry_claim(prior, kind="activation", replay=True)

    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            command = await conn.fetchrow(
                "SELECT * FROM decision_model_registry_activation_commands WHERE tenant_id=$1::uuid AND activation_command_id=$2 FOR SHARE",
                tenant_id,
                command_id,
            )
            if not command:
                return {"status": "not_found"}
            receipt = await conn.fetchrow(
                "SELECT activation_receipt_id FROM decision_model_registry_activation_receipts WHERE tenant_id=$1::uuid AND activation_command_id=$2",
                tenant_id,
                command_id,
            )
            if receipt:
                return {"status": "conflict", "reason": "activation_command_already_terminal"}
            replay = await find_replay()
            if replay is not None and replay["status"] != "ok":
                return replay
            from model_governance import activation_current

            if not await activation_current(conn, tenant_id, command):
                return {
                    "status": "conflict",
                    "reason": (
                        "owner_activation_withdrawn_after_claim"
                        if replay
                        else "owner_activation_policy_required"
                    ),
                }
            if replay is not None:
                return replay
            claim_id = (
                "regclaim_"
                + hashlib.sha256(f"{tenant_id}:{command_id}:{adapter_id}".encode()).hexdigest()[:20]
            )
            row = await conn.fetchrow(
                "INSERT INTO decision_model_registry_activation_claims (activation_claim_id,tenant_id,activation_command_id,adapter_id,delivery_token_hash) VALUES($1,$2::uuid,$3,$4,$5) ON CONFLICT DO NOTHING RETURNING *",
                claim_id,
                tenant_id,
                command_id,
                adapter_id,
                token_hash,
            )
            if row is None:
                return await find_replay() or {
                    "status": "conflict",
                    "reason": "activation_command_claimed_by_another_adapter",
                }
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="MODEL_REGISTRY_ACTIVATION_COMMAND_CLAIMED",
                aggregate_type="decision_model_registry_activation_claims",
                aggregate_id=claim_id,
                payload={"activation_command_id": command_id, "adapter_id": adapter_id},
            )
            return _authoritative_registry_claim(row, kind="activation", replay=False)
    finally:
        await conn.close()


def _authoritative_registry_receipt(row: Any, *, kind: str, replay: bool) -> dict[str, Any]:
    """First writes and retries expose the same persisted receipt identity."""
    return {
        "status": "ok",
        "replay": replay,
        "authoritative": True,
        "persisted": True,
        "tenant_id": str(row["tenant_id"]),
        f"{kind}_receipt_id": row[f"{kind}_receipt_id"],
        f"{kind}_command_id": row[f"{kind}_command_id"],
        f"{kind}_claim_id": row[f"{kind}_claim_id"],
        "adapter_id": row["adapter_id"],
        "recorded_by": row["recorded_by"],
        "receipt_state": row["receipt_state"],
        "registry_alias": row["registry_alias"],
        "active_artifact_digest": row["active_artifact_digest"],
    }


async def record_model_registry_activation_receipt(
    *, tenant_id: str, command_id: str, recorded_by: str, payload: Any
) -> dict[str, Any]:
    req_hash = _wx116_hash(payload.model_dump() if hasattr(payload, "model_dump") else payload)
    conn = await _connect()

    async def find_replay() -> dict[str, Any] | None:
        prior = await conn.fetchrow(
            """SELECT r.*, c.registry_alias, cl.adapter_id
            FROM decision_model_registry_activation_receipts r
            JOIN decision_model_registry_activation_commands c
              ON c.tenant_id=r.tenant_id AND c.activation_command_id=r.activation_command_id
            JOIN decision_model_registry_activation_claims cl
              ON cl.tenant_id=r.tenant_id AND cl.activation_claim_id=r.activation_claim_id
            WHERE r.tenant_id=$1::uuid AND r.idempotency_key=$2""",
            tenant_id,
            payload.idempotency_key,
        )
        if prior is None:
            return None
        # Keep old body hashes replay-compatible, but bind the path and trusted actor too.
        if (
            prior["request_hash"] != req_hash
            or prior["activation_command_id"] != command_id
            or prior["recorded_by"] != recorded_by
        ):
            return {"status": "conflict", "reason": "idempotency_key_payload_mismatch"}
        return _authoritative_registry_receipt(prior, kind="activation", replay=True)

    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            replay = await find_replay()
            if replay is not None:
                return replay
            command = await conn.fetchrow(
                "SELECT * FROM decision_model_registry_activation_commands WHERE tenant_id=$1::uuid AND activation_command_id=$2 FOR SHARE",
                tenant_id,
                command_id,
            )
            claim = await conn.fetchrow(
                "SELECT * FROM decision_model_registry_activation_claims WHERE tenant_id=$1::uuid AND activation_command_id=$2",
                tenant_id,
                command_id,
            )
            if not command or not claim:
                return {"status": "not_found"}
            if (
                claim["adapter_id"] != payload.adapter_id
                or claim["delivery_token_hash"]
                != hashlib.sha256(payload.delivery_token.encode()).hexdigest()
            ):
                return {"status": "conflict", "reason": "claim_proof_mismatch"}
            existing = await conn.fetchrow(
                "SELECT * FROM decision_model_registry_activation_receipts WHERE tenant_id=$1::uuid AND activation_command_id=$2",
                tenant_id,
                command_id,
            )
            if existing:
                return await find_replay() or {
                    "status": "conflict",
                    "reason": "activation_receipt_already_recorded",
                }
            if (
                payload.receipt_state == "activated"
                and payload.active_artifact_digest.lower()
                != command["candidate_artifact_digest"].lower()
            ):
                return {"status": "conflict", "reason": "active_artifact_digest_mismatch"}
            rid = (
                "regreceipt_"
                + hashlib.sha256(
                    f"{tenant_id}:{command_id}:{payload.idempotency_key}".encode()
                ).hexdigest()[:20]
            )
            row = await conn.fetchrow(
                """INSERT INTO decision_model_registry_activation_receipts
              (activation_receipt_id,tenant_id,activation_command_id,activation_claim_id,receipt_state,active_artifact_uri,active_artifact_digest,registry_version,failure_reason,receipt_payload,agronomic_cohorts,agronomic_cohort_fingerprint,recorded_by,idempotency_key,request_hash)
              VALUES($1,$2::uuid,$3,$4,$5,$6,$7,$8,$9,$10::jsonb,$11::jsonb,$12,$13,$14,$15) ON CONFLICT DO NOTHING RETURNING *""",
                rid,
                tenant_id,
                command_id,
                claim["activation_claim_id"],
                payload.receipt_state,
                payload.active_artifact_uri,
                payload.active_artifact_digest.lower() if payload.active_artifact_digest else None,
                payload.registry_version,
                payload.failure_reason,
                _json(payload.receipt_payload),
                _cohorts_passthrough(command["agronomic_cohorts"]),
                command["agronomic_cohort_fingerprint"],
                recorded_by,
                payload.idempotency_key,
                req_hash,
            )
            if row is None:
                return await find_replay() or {
                    "status": "conflict",
                    "reason": "activation_receipt_already_recorded",
                }
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="MODEL_REGISTRY_ACTIVATION_RECEIPT_RECORDED",
                aggregate_type="decision_model_registry_activation_receipts",
                aggregate_id=rid,
                payload={
                    "activation_command_id": command_id,
                    "receipt_state": payload.receipt_state,
                    "registry_alias": command["registry_alias"],
                },
            )
            return _authoritative_registry_receipt(
                {
                    **dict(row),
                    "registry_alias": command["registry_alias"],
                    "adapter_id": claim["adapter_id"],
                },
                kind="activation",
                replay=False,
            )
    finally:
        await conn.close()


def _authoritative_registry_rollback_command(row: Any, *, replay: bool) -> dict[str, Any]:
    return {
        "status": "ok",
        "replay": replay,
        "authoritative": True,
        "persisted": True,
        "tenant_id": str(row["tenant_id"]),
        "rollback_command_id": row["rollback_command_id"],
        "activation_receipt_id": row["activation_receipt_id"],
        "activation_command_id": row["activation_command_id"],
        "command_state": row["command_state"],
        "registry_alias": row["registry_alias"],
        "restore_artifact_digest": row["restore_artifact_digest"],
        "requested_by": row["requested_by"],
    }


async def create_model_registry_rollback_command(
    *, tenant_id: str, receipt_id: str, requested_by: str, payload: Any
) -> dict[str, Any]:
    req_hash = _wx116_hash(payload.model_dump() if hasattr(payload, "model_dump") else payload)
    conn = await _connect()

    async def find_replay() -> dict[str, Any] | None:
        prior = await conn.fetchrow(
            "SELECT * FROM decision_model_registry_rollback_commands WHERE tenant_id=$1::uuid AND idempotency_key=$2",
            tenant_id,
            payload.idempotency_key,
        )
        if prior is None:
            return None
        if (
            prior["request_hash"] != req_hash
            or prior["activation_receipt_id"] != receipt_id
            or prior["requested_by"] != requested_by
        ):
            return {"status": "conflict", "reason": "idempotency_key_payload_mismatch"}
        return _authoritative_registry_rollback_command(prior, replay=True)

    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            replay = await find_replay()
            if replay is not None:
                return replay
            receipt = await conn.fetchrow(
                """SELECT r.*, c.registry_alias,c.target_environment,c.previous_artifact_uri,c.previous_artifact_digest,c.candidate_artifact_uri,c.candidate_artifact_digest
              FROM decision_model_registry_activation_receipts r JOIN decision_model_registry_activation_commands c USING (activation_command_id)
              WHERE r.tenant_id=$1::uuid AND r.activation_receipt_id=$2 FOR SHARE""",
                tenant_id,
                receipt_id,
            )
            if not receipt:
                return {"status": "not_found"}
            if receipt["receipt_state"] != "activated":
                return {"status": "conflict", "reason": "only_activated_receipt_can_rollback"}
            rid = (
                "rollback_" + hashlib.sha256(f"{tenant_id}:{receipt_id}".encode()).hexdigest()[:20]
            )
            row = await conn.fetchrow(
                """INSERT INTO decision_model_registry_rollback_commands
              (rollback_command_id,tenant_id,activation_receipt_id,activation_command_id,registry_alias,target_environment,restore_artifact_uri,restore_artifact_digest,replace_artifact_uri,replace_artifact_digest,agronomic_cohorts,agronomic_cohort_fingerprint,requested_by,reason,idempotency_key,request_hash)
              VALUES($1,$2::uuid,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb,$12,$13,$14,$15,$16) ON CONFLICT DO NOTHING RETURNING *""",
                rid,
                tenant_id,
                receipt_id,
                receipt["activation_command_id"],
                receipt["registry_alias"],
                receipt["target_environment"],
                receipt["previous_artifact_uri"],
                receipt["previous_artifact_digest"],
                receipt["candidate_artifact_uri"],
                receipt["candidate_artifact_digest"],
                _cohorts_passthrough(receipt["agronomic_cohorts"]),
                receipt["agronomic_cohort_fingerprint"],
                requested_by,
                payload.reason,
                payload.idempotency_key,
                req_hash,
            )
            if not row:
                return await find_replay() or {
                    "status": "conflict",
                    "reason": "rollback_command_already_exists",
                }
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="MODEL_REGISTRY_ROLLBACK_COMMAND_CREATED",
                aggregate_type="decision_model_registry_rollback_commands",
                aggregate_id=rid,
                payload={
                    "activation_receipt_id": receipt_id,
                    "registry_alias": receipt["registry_alias"],
                    "restore_artifact_digest": receipt["previous_artifact_digest"],
                },
            )
            return _authoritative_registry_rollback_command(row, replay=False)
    finally:
        await conn.close()


# WX-11.7..WX-11.12 closed-loop completion ---------------------------------------
def _stable_hash(value: Any) -> str:
    return hashlib.sha256(
        json.dumps(value, sort_keys=True, separators=(",", ":"), default=str).encode()
    ).hexdigest()


async def claim_model_registry_rollback_command(
    *, tenant_id: str, command_id: str, adapter_id: str, delivery_token: str
) -> dict[str, Any]:
    conn = await _connect()
    token_hash = hashlib.sha256(delivery_token.encode()).hexdigest()

    async def find_replay() -> dict[str, Any] | None:
        prior = await conn.fetchrow(
            "SELECT * FROM decision_model_registry_rollback_claims WHERE tenant_id=$1::uuid AND rollback_command_id=$2",
            tenant_id,
            command_id,
        )
        if prior is None:
            return None
        if prior["adapter_id"] != adapter_id or prior["delivery_token_hash"] != token_hash:
            return {"status": "conflict", "reason": "rollback_command_claimed_by_another_adapter"}
        return _authoritative_registry_claim(prior, kind="rollback", replay=True)

    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            command = await conn.fetchrow(
                "SELECT * FROM decision_model_registry_rollback_commands WHERE tenant_id=$1::uuid AND rollback_command_id=$2 FOR SHARE",
                tenant_id,
                command_id,
            )
            if not command:
                return {"status": "not_found"}
            if await conn.fetchval(
                "SELECT 1 FROM decision_model_registry_rollback_receipts WHERE tenant_id=$1::uuid AND rollback_command_id=$2",
                tenant_id,
                command_id,
            ):
                return {"status": "conflict", "reason": "rollback_command_already_terminal"}
            replay = await find_replay()
            if replay is not None:
                return replay
            cid = (
                "rbclaim_"
                + hashlib.sha256(f"{tenant_id}:{command_id}:{adapter_id}".encode()).hexdigest()[:20]
            )
            row = await conn.fetchrow(
                "INSERT INTO decision_model_registry_rollback_claims (rollback_claim_id,tenant_id,rollback_command_id,adapter_id,delivery_token_hash) VALUES($1,$2::uuid,$3,$4,$5) ON CONFLICT DO NOTHING RETURNING *",
                cid,
                tenant_id,
                command_id,
                adapter_id,
                token_hash,
            )
            if row is None:
                return await find_replay() or {
                    "status": "conflict",
                    "reason": "rollback_command_claimed_by_another_adapter",
                }
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="MODEL_REGISTRY_ROLLBACK_COMMAND_CLAIMED",
                aggregate_type="decision_model_registry_rollback_claims",
                aggregate_id=cid,
                payload={"rollback_command_id": command_id, "adapter_id": adapter_id},
            )
            return _authoritative_registry_claim(row, kind="rollback", replay=False)
    finally:
        await conn.close()


async def record_model_registry_rollback_receipt(
    *, tenant_id: str, command_id: str, recorded_by: str, payload: Any
) -> dict[str, Any]:
    data = payload.model_dump() if hasattr(payload, "model_dump") else payload
    req_hash = _stable_hash(data)
    conn = await _connect()

    async def find_replay() -> dict[str, Any] | None:
        prior = await conn.fetchrow(
            """SELECT r.*, c.registry_alias, cl.adapter_id
            FROM decision_model_registry_rollback_receipts r
            JOIN decision_model_registry_rollback_commands c
              ON c.tenant_id=r.tenant_id AND c.rollback_command_id=r.rollback_command_id
            JOIN decision_model_registry_rollback_claims cl
              ON cl.tenant_id=r.tenant_id AND cl.rollback_claim_id=r.rollback_claim_id
            WHERE r.tenant_id=$1::uuid AND r.idempotency_key=$2""",
            tenant_id,
            payload.idempotency_key,
        )
        if prior is None:
            return None
        if (
            prior["request_hash"] != req_hash
            or prior["rollback_command_id"] != command_id
            or prior["recorded_by"] != recorded_by
        ):
            return {"status": "conflict", "reason": "idempotency_key_payload_mismatch"}
        return _authoritative_registry_receipt(prior, kind="rollback", replay=True)

    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            replay = await find_replay()
            if replay is not None:
                return replay
            command = await conn.fetchrow(
                "SELECT * FROM decision_model_registry_rollback_commands WHERE tenant_id=$1::uuid AND rollback_command_id=$2 FOR SHARE",
                tenant_id,
                command_id,
            )
            claim = await conn.fetchrow(
                "SELECT * FROM decision_model_registry_rollback_claims WHERE tenant_id=$1::uuid AND rollback_command_id=$2",
                tenant_id,
                command_id,
            )
            if not command or not claim:
                return {"status": "not_found"}
            if (
                claim["adapter_id"] != payload.adapter_id
                or claim["delivery_token_hash"]
                != hashlib.sha256(payload.delivery_token.encode()).hexdigest()
            ):
                return {"status": "conflict", "reason": "claim_proof_mismatch"}
            if (
                payload.receipt_state == "rolled_back"
                and payload.active_artifact_digest.lower()
                != command["restore_artifact_digest"].lower()
            ):
                return {"status": "conflict", "reason": "restored_artifact_digest_mismatch"}
            rid = (
                "rbreceipt_"
                + hashlib.sha256(
                    f"{tenant_id}:{command_id}:{payload.idempotency_key}".encode()
                ).hexdigest()[:20]
            )
            row = await conn.fetchrow(
                """INSERT INTO decision_model_registry_rollback_receipts(rollback_receipt_id,tenant_id,rollback_command_id,rollback_claim_id,receipt_state,active_artifact_uri,active_artifact_digest,registry_version,failure_reason,receipt_payload,agronomic_cohorts,agronomic_cohort_fingerprint,recorded_by,idempotency_key,request_hash) VALUES($1,$2::uuid,$3,$4,$5,$6,$7,$8,$9,$10::jsonb,$11::jsonb,$12,$13,$14,$15) ON CONFLICT DO NOTHING RETURNING *""",
                rid,
                tenant_id,
                command_id,
                claim["rollback_claim_id"],
                payload.receipt_state,
                payload.active_artifact_uri,
                payload.active_artifact_digest.lower() if payload.active_artifact_digest else None,
                payload.registry_version,
                payload.failure_reason,
                _json(payload.receipt_payload),
                _cohorts_passthrough(command["agronomic_cohorts"]),
                command["agronomic_cohort_fingerprint"],
                recorded_by,
                payload.idempotency_key,
                req_hash,
            )
            if row is None:
                return await find_replay() or {
                    "status": "conflict",
                    "reason": "rollback_receipt_already_recorded",
                }
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="MODEL_REGISTRY_ROLLBACK_RECEIPT_RECORDED",
                aggregate_type="decision_model_registry_rollback_receipts",
                aggregate_id=rid,
                payload={"rollback_command_id": command_id, "receipt_state": payload.receipt_state},
            )
            return _authoritative_registry_receipt(
                {
                    **dict(row),
                    "registry_alias": command["registry_alias"],
                    "adapter_id": claim["adapter_id"],
                },
                kind="rollback",
                replay=False,
            )
    finally:
        await conn.close()


async def get_active_model_state(
    *, tenant_id: str, model_id: str, feature_set_id: str | None, target_environment: str
) -> dict[str, Any]:
    conn = await _connect()
    try:
        async with conn.transaction():
            # 037 forces tenant RLS on the registry receipt/command tables: bind first.
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            row = await conn.fetchrow(
                """WITH activations AS (SELECT c.model_id,c.feature_set_id,c.target_environment,c.registry_alias,r.active_artifact_uri,r.active_artifact_digest,r.registry_version,r.recorded_at,'activated'::text transition_state,'activation'::text source_transition_type,r.activation_receipt_id source_receipt_id,r.agronomic_cohorts,r.agronomic_cohort_fingerprint FROM decision_model_registry_activation_receipts r JOIN decision_model_registry_activation_commands c USING(activation_command_id) WHERE r.tenant_id=$1::uuid AND r.receipt_state='activated'), rollbacks AS (SELECT c.model_id,c.feature_set_id,c.target_environment,c.registry_alias,r.active_artifact_uri,r.active_artifact_digest,r.registry_version,r.recorded_at,'rolled_back'::text transition_state,'rollback'::text source_transition_type,r.rollback_receipt_id source_receipt_id,r.agronomic_cohorts,r.agronomic_cohort_fingerprint FROM decision_model_registry_rollback_receipts r JOIN decision_model_registry_rollback_commands rb USING(rollback_command_id) JOIN decision_model_registry_activation_commands c ON c.activation_command_id=rb.activation_command_id WHERE r.tenant_id=$1::uuid AND r.receipt_state='rolled_back') SELECT * FROM (SELECT * FROM activations UNION ALL SELECT * FROM rollbacks) s WHERE model_id=$2 AND feature_set_id IS NOT DISTINCT FROM $3 AND target_environment=$4 ORDER BY recorded_at DESC LIMIT 1""",
                tenant_id,
                model_id,
                feature_set_id,
                target_environment,
            )
        if not row:
            return {"status": "not_found"}
        return {
            "status": "ok",
            "authoritative": True,
            "persisted": True,
            "read_only": True,
            **dict(row),
        }
    finally:
        await conn.close()


async def create_post_activation_verification(
    *, tenant_id: str, receipt_id: str, verified_by: str, payload: Any
) -> dict[str, Any]:
    data = payload.model_dump() if hasattr(payload, "model_dump") else payload
    req_hash = _stable_hash(data)
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            prior = await conn.fetchrow(
                "SELECT * FROM decision_model_post_activation_verifications WHERE tenant_id=$1::uuid AND idempotency_key=$2",
                tenant_id,
                payload.idempotency_key,
            )
            if prior:
                if prior["request_hash"] != req_hash:
                    return {"status": "conflict", "reason": "idempotency_key_payload_mismatch"}
                return {
                    "status": "ok",
                    "replay": True,
                    "authoritative": True,
                    "persisted": True,
                    "verification_id": prior["verification_id"],
                    "verification_state": prior["verification_state"],
                }
            receipt = await conn.fetchrow(
                "SELECT * FROM decision_model_registry_activation_receipts WHERE tenant_id=$1::uuid AND activation_receipt_id=$2 AND receipt_state='activated'",
                tenant_id,
                receipt_id,
            )
            if not receipt:
                return {"status": "not_found"}
            if payload.artifact_digest.lower() != receipt["active_artifact_digest"].lower():
                return {"status": "conflict", "reason": "artifact_digest_mismatch"}
            vid = "verify_" + hashlib.sha256(f"{tenant_id}:{receipt_id}".encode()).hexdigest()[:20]
            await conn.execute(
                """INSERT INTO decision_model_post_activation_verifications
                (verification_id,tenant_id,activation_receipt_id,verification_state,artifact_digest,checks,
                 latency_ms,error_rate,verified_by,verified_at,idempotency_key,request_hash,
                 agronomic_cohorts,agronomic_cohort_fingerprint)
                VALUES($1,$2::uuid,$3,$4,$5,$6::jsonb,$7,$8,$9,now(),$10,$11,$12::jsonb,$13)""",
                vid,
                tenant_id,
                receipt_id,
                payload.verification_state,
                payload.artifact_digest.lower(),
                _json(payload.checks),
                payload.latency_ms,
                payload.error_rate,
                verified_by,
                payload.idempotency_key,
                req_hash,
                _cohorts_passthrough(receipt["agronomic_cohorts"]),
                receipt["agronomic_cohort_fingerprint"],
            )
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="MODEL_POST_ACTIVATION_VERIFIED",
                aggregate_type="decision_model_post_activation_verifications",
                aggregate_id=vid,
                payload={
                    "activation_receipt_id": receipt_id,
                    "verification_state": payload.verification_state,
                },
            )
            return {
                "status": "ok",
                "replay": False,
                "authoritative": True,
                "persisted": True,
                "verification_id": vid,
                "verification_state": payload.verification_state,
            }
    finally:
        await conn.close()


async def create_rollout_plan(
    *, tenant_id: str, receipt_id: str, requested_by: str, payload: Any
) -> dict[str, Any]:
    data = payload.model_dump() if hasattr(payload, "model_dump") else payload
    req_hash = _stable_hash(data)
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            verification = await conn.fetchrow(
                "SELECT * FROM decision_model_post_activation_verifications WHERE tenant_id=$1::uuid AND activation_receipt_id=$2 AND verification_state IN ('verified_healthy','verified_degraded')",
                tenant_id,
                receipt_id,
            )
            if not verification:
                return {"status": "conflict", "reason": "post_activation_verification_required"}
            receipt = await conn.fetchrow(
                "SELECT * FROM decision_model_registry_activation_receipts WHERE tenant_id=$1::uuid AND activation_receipt_id=$2 AND receipt_state='activated'",
                tenant_id,
                receipt_id,
            )
            if not receipt:
                return {"status": "not_found", "reason": "activation_receipt_not_found"}
            rid = "rollout_" + hashlib.sha256(f"{tenant_id}:{receipt_id}".encode()).hexdigest()[:20]
            row = await conn.fetchrow(
                """INSERT INTO decision_model_rollout_plans(rollout_plan_id,tenant_id,activation_receipt_id,mode,traffic_percent,policy,agronomic_cohorts,agronomic_cohort_fingerprint,requested_by,idempotency_key,request_hash) VALUES($1,$2::uuid,$3,$4,$5,$6::jsonb,$7::jsonb,$8,$9,$10,$11) ON CONFLICT DO NOTHING RETURNING *""",
                rid,
                tenant_id,
                receipt_id,
                payload.mode,
                payload.traffic_percent,
                _json(payload.policy),
                _cohorts_passthrough(receipt["agronomic_cohorts"]),
                receipt["agronomic_cohort_fingerprint"],
                requested_by,
                payload.idempotency_key,
                req_hash,
            )
            if not row:
                return {"status": "conflict", "reason": "rollout_plan_already_exists"}
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="MODEL_ROLLOUT_PLAN_CREATED",
                aggregate_type="decision_model_rollout_plans",
                aggregate_id=rid,
                payload={
                    "activation_receipt_id": receipt_id,
                    "mode": payload.mode,
                    "traffic_percent": payload.traffic_percent,
                },
            )
            return {
                "status": "ok",
                "authoritative": True,
                "persisted": True,
                "rollout_plan_id": rid,
                "rollout_state": "planned",
            }
    finally:
        await conn.close()


async def record_monitoring_snapshot(
    *, tenant_id: str, captured_by: str, payload: Any
) -> dict[str, Any]:
    data = payload.model_dump() if hasattr(payload, "model_dump") else payload
    req_hash = _stable_hash(data)
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            active = await conn.fetchrow(
                """WITH activations AS (
                     SELECT c.model_id,c.feature_set_id,c.target_environment,r.recorded_at,
                            'activation'::text source_transition_type,r.activation_receipt_id source_receipt_id,
                            r.agronomic_cohorts,r.agronomic_cohort_fingerprint
                     FROM decision_model_registry_activation_receipts r
                     JOIN decision_model_registry_activation_commands c USING(activation_command_id)
                     WHERE r.tenant_id=$1::uuid AND r.receipt_state='activated'
                   ), rollbacks AS (
                     SELECT c.model_id,c.feature_set_id,c.target_environment,r.recorded_at,
                            'rollback'::text source_transition_type,r.rollback_receipt_id source_receipt_id,
                            r.agronomic_cohorts,r.agronomic_cohort_fingerprint
                     FROM decision_model_registry_rollback_receipts r
                     JOIN decision_model_registry_rollback_commands rb USING(rollback_command_id)
                     JOIN decision_model_registry_activation_commands c ON c.activation_command_id=rb.activation_command_id
                     WHERE r.tenant_id=$1::uuid AND r.receipt_state='rolled_back'
                   ) SELECT * FROM (SELECT * FROM activations UNION ALL SELECT * FROM rollbacks) s
                   WHERE model_id=$2 AND feature_set_id IS NOT DISTINCT FROM $3 AND target_environment=$4
                   ORDER BY recorded_at DESC LIMIT 1""",
                tenant_id,
                payload.model_id,
                payload.feature_set_id,
                payload.target_environment,
            )
            if not active:
                return {"status": "conflict", "reason": "active_model_receipt_required"}
            sid = (
                "monitor_"
                + hashlib.sha256(f"{tenant_id}:{payload.idempotency_key}".encode()).hexdigest()[:20]
            )
            row = await conn.fetchrow(
                """INSERT INTO decision_model_monitoring_snapshots
                (monitoring_snapshot_id,tenant_id,model_id,feature_set_id,target_environment,window_start,window_end,
                 sample_count,metrics,drift_state,source_receipt_id,source_transition_type,agronomic_cohorts,agronomic_cohort_fingerprint,
                 captured_by,idempotency_key,request_hash)
                VALUES($1,$2::uuid,$3,$4,$5,$6,$7,$8,$9::jsonb,$10,$11,$12,$13::jsonb,$14,$15,$16,$17)
                ON CONFLICT DO NOTHING RETURNING *""",
                sid,
                tenant_id,
                payload.model_id,
                payload.feature_set_id,
                payload.target_environment,
                payload.window_start,
                payload.window_end,
                payload.sample_count,
                _json(payload.metrics),
                payload.drift_state,
                active["source_receipt_id"],
                active["source_transition_type"],
                _cohorts_passthrough(active["agronomic_cohorts"]),
                active["agronomic_cohort_fingerprint"],
                captured_by,
                payload.idempotency_key,
                req_hash,
            )
            if not row:
                prior = await conn.fetchrow(
                    "SELECT * FROM decision_model_monitoring_snapshots WHERE tenant_id=$1::uuid AND idempotency_key=$2",
                    tenant_id,
                    payload.idempotency_key,
                )
                if prior and prior["request_hash"] == req_hash:
                    return {
                        "status": "ok",
                        "replay": True,
                        "authoritative": True,
                        "persisted": True,
                        "monitoring_snapshot_id": prior["monitoring_snapshot_id"],
                        "drift_state": prior["drift_state"],
                        "agronomic_cohort_fingerprint": prior["agronomic_cohort_fingerprint"],
                    }
                return {"status": "conflict", "reason": "monitoring_snapshot_idempotency_conflict"}
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="MODEL_MONITORING_SNAPSHOT_RECORDED",
                aggregate_type="decision_model_monitoring_snapshots",
                aggregate_id=sid,
                payload={
                    "model_id": payload.model_id,
                    "drift_state": payload.drift_state,
                    "sample_count": payload.sample_count,
                },
            )
            return {
                "status": "ok",
                "authoritative": True,
                "persisted": True,
                "monitoring_snapshot_id": sid,
                "drift_state": payload.drift_state,
            }
    finally:
        await conn.close()


async def create_retraining_request(
    *, tenant_id: str, requested_by: str, payload: Any
) -> dict[str, Any]:
    data = payload.model_dump() if hasattr(payload, "model_dump") else payload
    req_hash = _stable_hash(data)
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            target_environment = getattr(payload, "target_environment", "production")
            source_monitoring_snapshot_id = getattr(payload, "source_monitoring_snapshot_id", None)
            if source_monitoring_snapshot_id:
                monitoring = await conn.fetchrow(
                    "SELECT * FROM decision_model_monitoring_snapshots WHERE tenant_id=$1::uuid AND monitoring_snapshot_id=$2",
                    tenant_id,
                    source_monitoring_snapshot_id,
                )
            else:
                monitoring = await conn.fetchrow(
                    """SELECT * FROM decision_model_monitoring_snapshots
                       WHERE tenant_id=$1::uuid AND model_id=$2 AND feature_set_id IS NOT DISTINCT FROM $3
                         AND target_environment=$4
                       ORDER BY captured_at DESC LIMIT 1""",
                    tenant_id,
                    payload.model_id,
                    payload.feature_set_id,
                    target_environment,
                )
            if not monitoring:
                return {"status": "conflict", "reason": "monitoring_snapshot_required"}
            if monitoring["drift_state"] not in {"warning", "critical"}:
                return {"status": "conflict", "reason": "retraining_requires_drift_signal"}
            rid = (
                "retrain_"
                + hashlib.sha256(f"{tenant_id}:{payload.idempotency_key}".encode()).hexdigest()[:20]
            )
            row = await conn.fetchrow(
                """INSERT INTO decision_model_retraining_requests
                (retraining_request_id,tenant_id,model_id,feature_set_id,dataset_fingerprint,training_manifest,
                 code_version,hyperparameters,source_monitoring_snapshot_id,target_environment,
                 agronomic_cohorts,agronomic_cohort_fingerprint,requested_by,idempotency_key,request_hash)
                VALUES($1,$2::uuid,$3,$4,$5,$6::jsonb,$7,$8::jsonb,$9,$10,$11::jsonb,$12,$13,$14,$15)
                ON CONFLICT DO NOTHING RETURNING *""",
                rid,
                tenant_id,
                payload.model_id,
                payload.feature_set_id,
                payload.dataset_fingerprint.lower(),
                _json(payload.training_manifest),
                payload.code_version,
                _json(payload.hyperparameters),
                monitoring["monitoring_snapshot_id"],
                target_environment,
                _cohorts_passthrough(monitoring["agronomic_cohorts"]),
                monitoring["agronomic_cohort_fingerprint"],
                requested_by,
                payload.idempotency_key,
                req_hash,
            )
            if not row:
                prior = await conn.fetchrow(
                    "SELECT * FROM decision_model_retraining_requests WHERE tenant_id=$1::uuid AND idempotency_key=$2",
                    tenant_id,
                    payload.idempotency_key,
                )
                if prior and prior["request_hash"] == req_hash:
                    return {
                        "status": "ok",
                        "replay": True,
                        "authoritative": True,
                        "persisted": True,
                        "retraining_request_id": prior["retraining_request_id"],
                        "request_state": prior["request_state"],
                        "agronomic_cohort_fingerprint": prior["agronomic_cohort_fingerprint"],
                    }
                return {"status": "conflict", "reason": "retraining_request_idempotency_conflict"}
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="MODEL_RETRAINING_REQUEST_CREATED",
                aggregate_type="decision_model_retraining_requests",
                aggregate_id=rid,
                payload={
                    "model_id": payload.model_id,
                    "dataset_fingerprint": payload.dataset_fingerprint.lower(),
                },
            )
            return {
                "status": "ok",
                "authoritative": True,
                "persisted": True,
                "retraining_request_id": rid,
                "request_state": "queued",
            }
    finally:
        await conn.close()


# --- WX-12.1 runtime integration: work feed + rollout/retraining dispatch receipts -----------


async def list_runtime_work(
    *,
    tenant_id: str,
    worker_id: str,
    limit: int = 20,
    include_model_lifecycle: bool | None = None,
) -> dict[str, Any]:
    """Authoritative pending-work feed for the model-registry-adapter runtime.

    Aggregates the not-yet-acknowledged items across the WX-11/WX-12 lifecycle: registry
    activation/rollback commands still needing a receipt, activation receipts awaiting
    post-activation verification, rollout plans awaiting an application receipt, and retraining
    requests awaiting a dispatch receipt. Read-only projection over the SoR tables; fail-closed.

    With the WX-12 loop stopped (W4-05, ``include_model_lifecycle`` false, the default when the
    flag is off) the query itself keeps only the WX-11.6 activation/rollback commands: the WX-12
    rows are neither returned nor leased, so they stay pending and reappear when it is on.
    """
    lim = max(1, min(int(limit or 20), 100))
    if include_model_lifecycle is None:
        include_model_lifecycle = model_lifecycle_enabled()
    conn = await _connect()
    try:
        async with conn.transaction():
            # 037 forces tenant RLS on every WX-11/WX-12 table below, including the lease
            # table: bind the tenant first. The feed read and the lease upserts now commit
            # together (one transaction) instead of one autocommit per lease; a concurrent
            # replica's upsert on the same key waits for this commit, then loses on the
            # unexpired-lease predicate, so the at-most-one-holder guarantee is unchanged.
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            rows = await conn.fetch(
                """
                WITH work AS (
                    SELECT 'activation_command'::text AS work_type, c.created_at AS at,
                           jsonb_build_object(
                             'activation_command_id', c.activation_command_id,
                             'model_id', c.model_id,
                             'target_environment', c.target_environment,
                             'registry_alias', c.registry_alias,
                             'previous_artifact_digest', c.previous_artifact_digest,
                             'candidate_artifact_uri', c.candidate_artifact_uri,
                             'candidate_artifact_digest', c.candidate_artifact_digest) AS payload
                    FROM decision_model_registry_activation_commands c
                    WHERE c.tenant_id=$1::uuid
                      AND NOT EXISTS (SELECT 1 FROM decision_model_registry_activation_receipts r
                                      WHERE r.tenant_id=c.tenant_id AND r.activation_command_id=c.activation_command_id)
                    UNION ALL
                    SELECT 'rollback_command', rc.requested_at,
                           jsonb_build_object(
                             'rollback_command_id', rc.rollback_command_id,
                             'model_id', ac.model_id,
                             'target_environment', rc.target_environment,
                             'registry_alias', rc.registry_alias,
                             'replace_artifact_digest', rc.replace_artifact_digest,
                             'restore_artifact_uri', rc.restore_artifact_uri,
                             'restore_artifact_digest', rc.restore_artifact_digest)
                    FROM decision_model_registry_rollback_commands rc
                    JOIN decision_model_registry_activation_commands ac
                      ON ac.tenant_id=rc.tenant_id AND ac.activation_command_id=rc.activation_command_id
                    WHERE rc.tenant_id=$1::uuid
                      AND NOT EXISTS (SELECT 1 FROM decision_model_registry_rollback_receipts rr
                                      WHERE rr.tenant_id=rc.tenant_id AND rr.rollback_command_id=rc.rollback_command_id)
                    UNION ALL
                    SELECT 'post_activation_verification', ar.recorded_at,
                           jsonb_build_object(
                             'activation_receipt_id', ar.activation_receipt_id,
                             'model_id', ac.model_id,
                             'feature_set_id', ac.feature_set_id,
                             'target_environment', ac.target_environment,
                             'active_artifact_uri', ar.active_artifact_uri,
                             'active_artifact_digest', ar.active_artifact_digest)
                    FROM decision_model_registry_activation_receipts ar
                    JOIN decision_model_registry_activation_commands ac
                      ON ac.tenant_id=ar.tenant_id AND ac.activation_command_id=ar.activation_command_id
                    WHERE ar.tenant_id=$1::uuid AND ar.receipt_state='activated'
                      AND NOT EXISTS (SELECT 1 FROM decision_model_post_activation_verifications v
                                      WHERE v.tenant_id=ar.tenant_id AND v.activation_receipt_id=ar.activation_receipt_id)
                    UNION ALL
                    SELECT 'rollout_apply', rp.requested_at,
                           jsonb_build_object(
                             'rollout_plan_id', rp.rollout_plan_id,
                             'model_id', ac.model_id,
                             'feature_set_id', ac.feature_set_id,
                             'target_environment', ac.target_environment,
                             'rollout_mode', rp.mode,
                             'traffic_percent', rp.traffic_percent,
                             'candidate_artifact_digest', ac.candidate_artifact_digest,
                             -- CAS invariant is derived from the activation *receipt* (what is actually
                             -- live now), not the pre-activation pointer: the controller confirms the
                             -- active artifact matches what activation recorded before shifting traffic.
                             'expected_active_artifact_digest', ar.active_artifact_digest)
                    FROM decision_model_rollout_plans rp
                    JOIN decision_model_registry_activation_receipts ar
                      ON ar.tenant_id=rp.tenant_id AND ar.activation_receipt_id=rp.activation_receipt_id
                    JOIN decision_model_registry_activation_commands ac
                      ON ac.tenant_id=ar.tenant_id AND ac.activation_command_id=ar.activation_command_id
                    WHERE rp.tenant_id=$1::uuid
                      AND NOT EXISTS (SELECT 1 FROM decision_model_rollout_receipts rr
                                      WHERE rr.tenant_id=rp.tenant_id AND rr.rollout_plan_id=rp.rollout_plan_id)
                    UNION ALL
                    SELECT 'retraining_dispatch', tr.requested_at,
                           jsonb_build_object(
                             'retraining_request_id', tr.retraining_request_id,
                             'model_id', tr.model_id,
                             'feature_set_id', tr.feature_set_id,
                             'dataset_fingerprint', tr.dataset_fingerprint,
                             'training_manifest', tr.training_manifest,
                             'code_version', tr.code_version,
                             'hyperparameters', tr.hyperparameters)
                    FROM decision_model_retraining_requests tr
                    WHERE tr.tenant_id=$1::uuid
                      AND NOT EXISTS (SELECT 1 FROM decision_model_retraining_dispatch_receipts dr
                                      WHERE dr.tenant_id=tr.tenant_id AND dr.retraining_request_id=tr.retraining_request_id)
                    UNION ALL
                    -- WX-12.3 scheduled monitoring: emit the latest fully-elapsed window that has no
                    -- snapshot yet. Window boundaries tile from a second-truncated anchor so the ISO
                    -- string round-trips exactly through the runtime and back into the snapshot row
                    -- (progression is derived from the append-only snapshot, not mutable state).
                    SELECT 'monitoring_window', mw.we,
                           jsonb_build_object(
                             'schedule_id', s.schedule_id,
                             'work_key', s.schedule_id,
                             'active_state', jsonb_build_object(
                               'model_id', s.model_id,
                               'feature_set_id', s.feature_set_id,
                               'target_environment', s.target_environment),
                             'window_start', to_char(mw.ws AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'),
                             'window_end', to_char(mw.we AT TIME ZONE 'UTC', 'YYYY-MM-DD"T"HH24:MI:SS"Z"'))
                    FROM decision_model_runtime_schedules s
                    CROSS JOIN LATERAL (
                      SELECT date_trunc('second', s.anchor_at)
                               + make_interval(secs => floor(EXTRACT(EPOCH FROM (now() - date_trunc('second', s.anchor_at))) / s.period_seconds) * s.period_seconds)
                               AS we,
                             date_trunc('second', s.anchor_at)
                               + make_interval(secs => (floor(EXTRACT(EPOCH FROM (now() - date_trunc('second', s.anchor_at))) / s.period_seconds) - 1) * s.period_seconds)
                               AS ws,
                             floor(EXTRACT(EPOCH FROM (now() - date_trunc('second', s.anchor_at))) / s.period_seconds)::bigint AS n
                    ) mw
                    WHERE s.tenant_id=$1::uuid AND s.enabled AND s.kind='monitoring_window' AND mw.n >= 1
                      AND NOT EXISTS (SELECT 1 FROM decision_model_monitoring_snapshots ms
                                      WHERE ms.tenant_id=s.tenant_id AND ms.model_id=s.model_id
                                        AND ms.target_environment=s.target_environment
                                        AND ms.window_start=mw.ws AND ms.window_end=mw.we)
                    UNION ALL
                    -- WX-12.3 scheduled reconciliation: due when no reconcile evidence exists within the
                    -- last period for this (model, environment). period_index gives the runtime a
                    -- deterministic idempotency bucket.
                    SELECT 'active_state_reconcile', now(),
                           jsonb_build_object(
                             'schedule_id', s.schedule_id,
                             'work_key', s.schedule_id,
                             'model_id', s.model_id,
                             'feature_set_id', s.feature_set_id,
                             'target_environment', s.target_environment,
                             'period_index', floor(EXTRACT(EPOCH FROM (now() - date_trunc('second', s.anchor_at))) / s.period_seconds)::bigint)
                    FROM decision_model_runtime_schedules s
                    WHERE s.tenant_id=$1::uuid AND s.enabled AND s.kind='active_state_reconcile'
                      AND NOT EXISTS (SELECT 1 FROM decision_model_reconcile_evidence re
                                      WHERE re.tenant_id=s.tenant_id AND re.model_id=s.model_id
                                        AND re.target_environment=s.target_environment
                                        AND re.checked_at > now() - make_interval(secs => s.period_seconds))
                )
                SELECT work_type, payload FROM work
                 WHERE $3::boolean OR work_type IN ('activation_command', 'rollback_command')
                 ORDER BY at ASC LIMIT $2
                """,
                tenant_id,
                lim,
                bool(include_model_lifecycle),
            )
            # Multi-replica safety: activation/rollback already have claim tables (the worker claims
            # atomically). For the side-effecting types below, take a durable lease here so at most one
            # replica receives each item; an expired lease is reclaimable (attempt++). The lease insert
            # is the real guard — even if two workers saw the same candidate, only one wins.
            lease_seconds = max(30, int(os.getenv("RUNTIME_WORK_LEASE_SECONDS", "120")))
            claimed_types = {
                "post_activation_verification": "activation_receipt_id",
                "rollout_apply": "rollout_plan_id",
                "retraining_dispatch": "retraining_request_id",
                # scheduled types lease per schedule (bounded: one claim row per schedule; a live
                # lease from the previous window delays the next by at most lease_seconds).
                "monitoring_window": "work_key",
                "active_state_reconcile": "work_key",
            }
            items: list[dict[str, Any]] = []
            for r in rows:
                wt = r["work_type"]
                payload = (
                    r["payload"] if isinstance(r["payload"], dict) else json.loads(r["payload"])
                )
                key_field = claimed_types.get(wt)
                if key_field is not None:
                    work_key = payload[key_field]
                    claim_id = (
                        "wkclaim_"
                        + hashlib.sha256(f"{tenant_id}:{wt}:{work_key}".encode()).hexdigest()[:20]
                    )
                    won = await conn.fetchval(
                        """INSERT INTO decision_model_runtime_work_claims
                             (work_claim_id,tenant_id,work_type,work_key,worker_id,lease_expires_at)
                           VALUES($1,$2::uuid,$3,$4,$5, now() + make_interval(secs => $6))
                           ON CONFLICT (tenant_id,work_type,work_key) DO UPDATE
                             SET worker_id=EXCLUDED.worker_id, lease_expires_at=EXCLUDED.lease_expires_at,
                                 attempt=decision_model_runtime_work_claims.attempt+1,
                                 claimed_at=now(), heartbeat_at=now()
                             WHERE decision_model_runtime_work_claims.lease_expires_at < now()
                           RETURNING work_claim_id""",
                        claim_id,
                        tenant_id,
                        wt,
                        work_key,
                        worker_id,
                        lease_seconds,
                    )
                    if not won:
                        continue  # another replica holds a live lease on this item
                    payload["work_claim_id"] = claim_id
                items.append({"work_type": wt, "payload": payload})
            return {"status": "ok", "authoritative": True, "worker_id": worker_id, "items": items}
    finally:
        await conn.close()


async def record_rollout_receipt(
    *, tenant_id: str, recorded_by: str, rollout_plan_id: str, payload: Any
) -> dict[str, Any]:
    data = payload.model_dump() if hasattr(payload, "model_dump") else vars(payload)
    req_hash = _stable_hash({"rollout_plan_id": rollout_plan_id, **data})
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            plan = await conn.fetchrow(
                "SELECT * FROM decision_model_rollout_plans WHERE tenant_id=$1::uuid AND rollout_plan_id=$2",
                tenant_id,
                rollout_plan_id,
            )
            if not plan:
                return {"status": "not_found", "reason": "rollout_plan_not_found"}
            rid = (
                "rollrcpt_"
                + hashlib.sha256(f"{tenant_id}:{rollout_plan_id}".encode()).hexdigest()[:20]
            )
            row = await conn.fetchrow(
                """INSERT INTO decision_model_rollout_receipts(rollout_receipt_id,tenant_id,rollout_plan_id,receipt_state,controller_id,observed_traffic_percent,candidate_artifact_digest,routing_version,failure_reason,receipt_payload,agronomic_cohorts,agronomic_cohort_fingerprint,recorded_by,idempotency_key,request_hash) VALUES($1,$2::uuid,$3,$4,$5,$6,$7,$8,$9,$10::jsonb,$11::jsonb,$12,$13,$14,$15) ON CONFLICT DO NOTHING RETURNING *""",
                rid,
                tenant_id,
                rollout_plan_id,
                payload.receipt_state,
                payload.controller_id,
                payload.observed_traffic_percent,
                payload.candidate_artifact_digest,
                payload.routing_version,
                payload.failure_reason,
                _json(payload.receipt_payload),
                _cohorts_passthrough(plan["agronomic_cohorts"]),
                plan["agronomic_cohort_fingerprint"],
                recorded_by,
                payload.idempotency_key,
                req_hash,
            )
            if not row:
                # idempotent replay: an identical retry (same request_hash) after a lost response
                # must return the original receipt, not a spurious 409. Only a genuinely different
                # payload for the same plan is a conflict.
                existing = await conn.fetchrow(
                    "SELECT rollout_receipt_id, request_hash, receipt_state FROM decision_model_rollout_receipts WHERE tenant_id=$1::uuid AND rollout_plan_id=$2",
                    tenant_id,
                    rollout_plan_id,
                )
                if existing and existing["request_hash"] == req_hash:
                    return {
                        "status": "ok",
                        "replay": True,
                        "authoritative": True,
                        "persisted": True,
                        "rollout_receipt_id": existing["rollout_receipt_id"],
                        "receipt_state": existing["receipt_state"],
                    }
                return {"status": "conflict", "reason": "rollout_receipt_conflict"}
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="MODEL_ROLLOUT_RECEIPT_RECORDED",
                aggregate_type="decision_model_rollout_receipts",
                aggregate_id=rid,
                payload={
                    "rollout_plan_id": rollout_plan_id,
                    "receipt_state": payload.receipt_state,
                },
            )
            return {
                "status": "ok",
                "authoritative": True,
                "persisted": True,
                "rollout_receipt_id": rid,
                "receipt_state": payload.receipt_state,
            }
    finally:
        await conn.close()


async def record_retraining_dispatch_receipt(
    *, tenant_id: str, recorded_by: str, retraining_request_id: str, payload: Any
) -> dict[str, Any]:
    data = payload.model_dump() if hasattr(payload, "model_dump") else vars(payload)
    req_hash = _stable_hash({"retraining_request_id": retraining_request_id, **data})
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            request = await conn.fetchrow(
                "SELECT * FROM decision_model_retraining_requests WHERE tenant_id=$1::uuid AND retraining_request_id=$2",
                tenant_id,
                retraining_request_id,
            )
            if not request:
                return {"status": "not_found", "reason": "retraining_request_not_found"}
            rid = (
                "disprcpt_"
                + hashlib.sha256(f"{tenant_id}:{retraining_request_id}".encode()).hexdigest()[:20]
            )
            row = await conn.fetchrow(
                """INSERT INTO decision_model_retraining_dispatch_receipts(dispatch_receipt_id,tenant_id,retraining_request_id,dispatch_state,dispatcher_id,job_id,backend,failure_reason,receipt_payload,agronomic_cohorts,agronomic_cohort_fingerprint,recorded_by,idempotency_key,request_hash) VALUES($1,$2::uuid,$3,$4,$5,$6,$7,$8,$9::jsonb,$10::jsonb,$11,$12,$13,$14) ON CONFLICT DO NOTHING RETURNING *""",
                rid,
                tenant_id,
                retraining_request_id,
                payload.dispatch_state,
                payload.dispatcher_id,
                payload.job_id,
                payload.backend,
                payload.failure_reason,
                _json(payload.receipt_payload),
                _cohorts_passthrough(request["agronomic_cohorts"]),
                request["agronomic_cohort_fingerprint"],
                recorded_by,
                payload.idempotency_key,
                req_hash,
            )
            if not row:
                # idempotent replay: identical retry returns the original receipt (not a 409).
                existing = await conn.fetchrow(
                    "SELECT dispatch_receipt_id, request_hash, dispatch_state FROM decision_model_retraining_dispatch_receipts WHERE tenant_id=$1::uuid AND retraining_request_id=$2",
                    tenant_id,
                    retraining_request_id,
                )
                if existing and existing["request_hash"] == req_hash:
                    return {
                        "status": "ok",
                        "replay": True,
                        "authoritative": True,
                        "persisted": True,
                        "dispatch_receipt_id": existing["dispatch_receipt_id"],
                        "dispatch_state": existing["dispatch_state"],
                    }
                return {"status": "conflict", "reason": "dispatch_receipt_conflict"}
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="MODEL_RETRAINING_DISPATCH_RECEIPT_RECORDED",
                aggregate_type="decision_model_retraining_dispatch_receipts",
                aggregate_id=rid,
                payload={
                    "retraining_request_id": retraining_request_id,
                    "dispatch_state": payload.dispatch_state,
                },
            )
            return {
                "status": "ok",
                "authoritative": True,
                "persisted": True,
                "dispatch_receipt_id": rid,
                "dispatch_state": payload.dispatch_state,
            }
    finally:
        await conn.close()


# --- WX-12.3 durable runtime schedules + reconcile evidence ----------------------------------


async def create_runtime_schedule(
    *, tenant_id: str, created_by: str, payload: Any
) -> dict[str, Any]:
    data = payload.model_dump() if hasattr(payload, "model_dump") else vars(payload)
    req_hash = _stable_hash(data)
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            sid = (
                "sched_"
                + hashlib.sha256(
                    f"{tenant_id}:{payload.kind}:{payload.model_id}:{payload.target_environment}".encode()
                ).hexdigest()[:20]
            )
            row = await conn.fetchrow(
                """INSERT INTO decision_model_runtime_schedules(schedule_id,tenant_id,kind,model_id,feature_set_id,target_environment,period_seconds,created_by,idempotency_key,request_hash) VALUES($1,$2::uuid,$3,$4,$5,$6,$7,$8,$9,$10) ON CONFLICT DO NOTHING RETURNING *""",
                sid,
                tenant_id,
                payload.kind,
                payload.model_id,
                payload.feature_set_id,
                payload.target_environment,
                payload.period_seconds,
                created_by,
                payload.idempotency_key,
                req_hash,
            )
            if not row:
                existing = await conn.fetchrow(
                    "SELECT schedule_id, request_hash FROM decision_model_runtime_schedules WHERE tenant_id=$1::uuid AND kind=$2 AND model_id=$3 AND target_environment=$4",
                    tenant_id,
                    payload.kind,
                    payload.model_id,
                    payload.target_environment,
                )
                if existing and existing["request_hash"] == req_hash:
                    return {
                        "status": "ok",
                        "replay": True,
                        "authoritative": True,
                        "persisted": True,
                        "schedule_id": existing["schedule_id"],
                    }
                return {"status": "conflict", "reason": "runtime_schedule_conflict"}
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="MODEL_RUNTIME_SCHEDULE_CREATED",
                aggregate_type="decision_model_runtime_schedules",
                aggregate_id=sid,
                payload={
                    "kind": payload.kind,
                    "model_id": payload.model_id,
                    "target_environment": payload.target_environment,
                    "period_seconds": payload.period_seconds,
                },
            )
            return {
                "status": "ok",
                "authoritative": True,
                "persisted": True,
                "schedule_id": sid,
            }
    finally:
        await conn.close()


async def record_reconcile_evidence(
    *, tenant_id: str, recorded_by: str, payload: Any
) -> dict[str, Any]:
    data = payload.model_dump() if hasattr(payload, "model_dump") else vars(payload)
    req_hash = _stable_hash(data)
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            rid = (
                "reccheck_"
                + hashlib.sha256(f"{tenant_id}:{payload.idempotency_key}".encode()).hexdigest()[:20]
            )
            row = await conn.fetchrow(
                """INSERT INTO decision_model_reconcile_evidence(reconcile_id,tenant_id,schedule_id,model_id,feature_set_id,target_environment,expected_artifact_digest,observed_artifact_digest,drift_detected,registry_version,evidence_payload,recorded_by,idempotency_key,request_hash) VALUES($1,$2::uuid,$3,$4,$5,$6,$7,$8,$9,$10,$11::jsonb,$12,$13,$14) ON CONFLICT DO NOTHING RETURNING *""",
                rid,
                tenant_id,
                payload.schedule_id,
                payload.model_id,
                payload.feature_set_id,
                payload.target_environment,
                payload.expected_artifact_digest,
                payload.observed_artifact_digest,
                payload.drift_detected,
                payload.registry_version,
                _json(payload.evidence_payload),
                recorded_by,
                payload.idempotency_key,
                req_hash,
            )
            if not row:
                existing = await conn.fetchrow(
                    "SELECT reconcile_id, request_hash, drift_detected FROM decision_model_reconcile_evidence WHERE tenant_id=$1::uuid AND idempotency_key=$2",
                    tenant_id,
                    payload.idempotency_key,
                )
                if existing and existing["request_hash"] == req_hash:
                    return {
                        "status": "ok",
                        "replay": True,
                        "authoritative": True,
                        "persisted": True,
                        "reconcile_id": existing["reconcile_id"],
                        "drift_detected": existing["drift_detected"],
                    }
                return {"status": "conflict", "reason": "reconcile_evidence_conflict"}
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="MODEL_RECONCILE_EVIDENCE_RECORDED",
                aggregate_type="decision_model_reconcile_evidence",
                aggregate_id=rid,
                payload={
                    "model_id": payload.model_id,
                    "target_environment": payload.target_environment,
                    "drift_detected": payload.drift_detected,
                },
            )
            return {
                "status": "ok",
                "authoritative": True,
                "persisted": True,
                "reconcile_id": rid,
                "drift_detected": payload.drift_detected,
            }
    finally:
        await conn.close()


# --- AC-1 agronomic context: composer persistence + decision binding validation ---------------


def _soil_identity_violations(
    soil: Any, *, tenant_id: str, field_id: str, cutoff: datetime
) -> list[dict]:
    """Check the supplied canonical field profile, including one stored before migration 038."""
    if not isinstance(soil, dict) or not ("profile_id" in soil or "profile_hash" in soil):
        return []
    from shared.contracts.soil import validate_soil_profile_snapshot

    profile, issues = validate_soil_profile_snapshot(soil)
    if profile is None:
        return [{"code": "invalid_canonical_soil_profile", "issues": issues}]
    violations = []
    if profile.field_id != field_id:
        violations.append({"code": "soil_field_mismatch"})
    if profile.tenant_id and str(profile.tenant_id) != str(tenant_id):
        violations.append({"code": "soil_tenant_mismatch"})
    if profile.data_available_at > cutoff:
        violations.append({"code": "soil_profile_after_cutoff"})
    return violations


async def compose_agronomic_context(
    *, tenant_id: str, created_by: str, payload: Any
) -> dict[str, Any]:
    """Persist the three immutable context contracts in ONE transaction, fail-closed.

    Point-in-time policy runs BEFORE any write (typed violations, never silent synthesis).
    Content hashes make replay deterministic: identical content => the same snapshot is reused.
    """
    from agronomic_context.point_in_time import validate_composition

    violations = validate_composition(payload)
    violations.extend(
        _soil_identity_violations(
            payload.context.get("soil"),
            tenant_id=tenant_id,
            field_id=payload.field_id,
            cutoff=payload.decision_cutoff_time,
        )
    )
    if violations:
        return {"status": "rejected", "reason": "point_in_time_policy", "violations": violations}

    ctx_content = {
        "field_id": payload.field_id,
        "season_id": payload.season_id,
        "as_of_time": payload.as_of_time.isoformat(),
        "schema_version": payload.schema_version,
        "composer_version": payload.composer_version,
        "context": payload.context,
    }
    ctx_hash = _stable_hash(ctx_content)
    hist_content = {
        "field_id": payload.field_id,
        "season_id": payload.season_id,
        "as_of_time": payload.as_of_time.isoformat(),
        "history_from": payload.historical.history_from.isoformat(),
        "history_to": payload.historical.history_to.isoformat(),
        "manifest_version": payload.historical.manifest_version,
        "history": payload.historical.history,
    }
    hist_hash = _stable_hash(hist_content)
    feats = [f.model_dump(mode="json") for f in payload.features]
    manifest_hash = _stable_hash({"field_id": payload.field_id, "features": feats})
    req_hash = _stable_hash({"ctx": ctx_hash, "hist": hist_hash, "manifest": manifest_hash})

    # New row ids include tenant scope because the primary keys are globally unique.
    sid = "agctx_" + _stable_hash([tenant_id, ctx_hash])[:20]
    hid = "fhist_" + _stable_hash([tenant_id, hist_hash])[:20]
    mid = (
        "fmanif_"
        + _stable_hash(
            [
                tenant_id,
                manifest_hash,
                payload.as_of_time.isoformat(),
                payload.decision_cutoff_time.isoformat(),
            ]
        )[:20]
    )
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            # Component rows may be shared by requests with different idempotency keys.
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1,0))",
                f"agronomic-compose:{tenant_id}:{payload.field_id}",
            )
            await conn.execute(
                "SELECT pg_advisory_xact_lock(hashtextextended($1,0))",
                f"agronomic-key:{tenant_id}:{payload.idempotency_key}",
            )
            existing = await conn.fetchrow(
                """SELECT c.snapshot_id,c.historical_snapshot_id,c.feature_manifest_id,c.request_hash,
                          m.decision_cutoff_time
                   FROM decision_context_compositions c JOIN decision_feature_manifests m
                     ON m.tenant_id=c.tenant_id AND m.feature_manifest_id=c.feature_manifest_id
                   WHERE c.tenant_id=$1::uuid AND c.idempotency_key=$2""",
                tenant_id,
                payload.idempotency_key,
            )
            if existing is None:
                # Before migration 038, original keys were saved on the context row,
                # with deterministic historic ids. Only replay a provable old write.
                existing = await conn.fetchrow(
                    """SELECT c.snapshot_id,c.request_hash,h.historical_snapshot_id,
                              m.feature_manifest_id,m.decision_cutoff_time
                       FROM decision_agronomic_context_snapshots c
                       LEFT JOIN decision_field_historical_context_snapshots h
                         ON h.tenant_id=c.tenant_id AND h.historical_snapshot_id=$3
                       LEFT JOIN decision_feature_manifests m
                         ON m.tenant_id=c.tenant_id AND m.feature_manifest_id=$4
                       WHERE c.tenant_id=$1::uuid AND c.idempotency_key=$2""",
                    tenant_id,
                    payload.idempotency_key,
                    "fhist_" + hist_hash[:20],
                    "fmanif_" + manifest_hash[:20],
                )
            if existing:
                if (
                    existing["request_hash"] != req_hash
                    or existing["decision_cutoff_time"] != payload.decision_cutoff_time
                    or not existing["historical_snapshot_id"]
                ):
                    return {"status": "conflict", "reason": "context_idempotency_conflict"}
                return {
                    "status": "ok",
                    "replay": True,
                    "authoritative": True,
                    "persisted": True,
                    "snapshot_id": existing["snapshot_id"],
                    "historical_snapshot_id": existing["historical_snapshot_id"],
                    "feature_manifest_id": existing["feature_manifest_id"],
                    "feature_manifest_hash": manifest_hash,
                    "content_hash": ctx_hash,
                }
            reused = await conn.fetchval(
                "SELECT snapshot_id FROM decision_agronomic_context_snapshots WHERE tenant_id=$1::uuid AND content_hash=$2",
                tenant_id,
                ctx_hash,
            )
            if not reused:
                await conn.execute(
                    """INSERT INTO decision_agronomic_context_snapshots(snapshot_id,tenant_id,field_id,season_id,as_of_time,schema_version,composer_version,context,content_hash,created_by,idempotency_key,request_hash)
                       VALUES($1,$2::uuid,$3,$4,$5,$6,$7,$8::jsonb,$9,$10,$11,$12)""",
                    sid,
                    tenant_id,
                    payload.field_id,
                    payload.season_id,
                    payload.as_of_time,
                    payload.schema_version,
                    payload.composer_version,
                    _json(payload.context),
                    ctx_hash,
                    created_by,
                    payload.idempotency_key,
                    req_hash,
                )
            else:
                sid = reused
            await conn.execute(
                """INSERT INTO decision_field_historical_context_snapshots(historical_snapshot_id,tenant_id,field_id,season_id,as_of_time,history_from,history_to,manifest_version,history,content_hash,created_by,idempotency_key,request_hash)
                   VALUES($1,$2::uuid,$3,$4,$5,$6,$7,$8,$9::jsonb,$10,$11,$12,$13)
                   ON CONFLICT (historical_snapshot_id) DO NOTHING""",
                hid,
                tenant_id,
                payload.field_id,
                payload.season_id,
                payload.as_of_time,
                payload.historical.history_from,
                payload.historical.history_to,
                payload.historical.manifest_version,
                _json(payload.historical.history),
                hist_hash,
                created_by,
                "hist:" + payload.idempotency_key,
                req_hash,
            )
            inserted_manifest = await conn.fetchval(
                """INSERT INTO decision_feature_manifests(feature_manifest_id,tenant_id,field_id,as_of_time,decision_cutoff_time,content_hash,created_by,idempotency_key,request_hash)
                   VALUES($1,$2::uuid,$3,$4,$5,$6,$7,$8,$9)
                   ON CONFLICT (feature_manifest_id) DO NOTHING RETURNING feature_manifest_id""",
                mid,
                tenant_id,
                payload.field_id,
                payload.as_of_time,
                payload.decision_cutoff_time,
                manifest_hash,
                created_by,
                "manif:" + payload.idempotency_key,
                req_hash,
            )
            if inserted_manifest:
                for f in payload.features:
                    await conn.execute(
                        """INSERT INTO decision_feature_manifest_entries(entry_id,tenant_id,feature_manifest_id,name,value,unit,source_service,source_snapshot_id,observed_at,available_at,quality_status,formula_version,spatial_scope,temporal_scope)
                           VALUES($1,$2::uuid,$3,$4,$5::jsonb,$6,$7,$8,$9,$10,$11,$12,$13,$14)""",
                        "fme_" + hashlib.sha256(f"{mid}:{f.name}".encode()).hexdigest()[:20],
                        tenant_id,
                        mid,
                        f.name,
                        _json(f.value),
                        f.unit,
                        f.source_service,
                        f.source_snapshot_id,
                        f.observed_at,
                        f.available_at,
                        f.quality_status,
                        f.formula_version,
                        f.spatial_scope,
                        f.temporal_scope,
                    )
            await conn.execute(
                """INSERT INTO decision_context_compositions
                   (tenant_id,idempotency_key,snapshot_id,historical_snapshot_id,feature_manifest_id,request_hash)
                   VALUES($1::uuid,$2,$3,$4,$5,$6)""",
                tenant_id,
                payload.idempotency_key,
                sid,
                hid,
                mid,
                req_hash,
            )
            await emit_outbox_event(
                conn,
                tenant_id=tenant_id,
                event_type="AGRONOMIC_CONTEXT_COMPOSED",
                aggregate_type="decision_agronomic_context_snapshots",
                aggregate_id=sid,
                payload={"field_id": payload.field_id, "content_hash": ctx_hash},
            )
            return {
                "status": "ok",
                "authoritative": True,
                "persisted": True,
                "snapshot_id": sid,
                "historical_snapshot_id": hid,
                "feature_manifest_id": mid,
                # AC-1 requires the decision to pin the manifest hash; return the one stored so
                # producers never have to recompute the canonical hash themselves.
                "feature_manifest_hash": manifest_hash,
                "content_hash": ctx_hash,
                "feature_count": len(payload.features),
            }
    finally:
        await conn.close()


async def get_context_snapshot(*, tenant_id: str, snapshot_id: str) -> dict[str, Any]:
    conn = await _connect()
    try:
        async with conn.transaction():
            # 037 forces tenant RLS on context snapshots: bind first.
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            row = await conn.fetchrow(
                "SELECT snapshot_id, field_id, season_id, as_of_time, schema_version, composer_version, context, content_hash, created_by, created_at FROM decision_agronomic_context_snapshots WHERE tenant_id=$1::uuid AND snapshot_id=$2",
                tenant_id,
                snapshot_id,
            )
            if not row:
                return {"status": "not_found"}
            out = dict(row)
            if not isinstance(out.get("context"), dict):
                out["context"] = json.loads(out["context"])
            for k in ("as_of_time", "created_at"):
                out[k] = out[k].isoformat()
            return {"status": "ok", "snapshot": out}
    finally:
        await conn.close()


def _iso(value: Any) -> Any:
    return value.isoformat() if hasattr(value, "isoformat") else value


def _jsonish(value: Any) -> Any:
    if isinstance(value, str):
        try:
            return json.loads(value)
        except (ValueError, TypeError):
            return value
    return value


async def get_decision_agronomic_evidence(*, tenant_id: str, decision_id: str) -> dict[str, Any]:
    """Phase E: the full agronomic evidence chain behind one governed decision.

    Read-only join of the decision's AC-1/AC-6 lineage: the composed context snapshot,
    the bounded historical projection, the feature manifest with every PIT-stamped entry,
    and the vegetation evidence snapshot when linked. Nothing is synthesized — absent
    references are returned as null so the UI shows honest gaps (legacy_unbound decisions
    have no context by design).
    """
    conn = await _connect()
    try:
        async with conn.transaction():
            # Every table read here is FORCE-RLS (decision_record since v78, the AC-1
            # snapshot/manifest tables since 037): one transaction, tenant bound first.
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            decision = await conn.fetchrow(
                """SELECT decision_id, field_id, season_id, crop_id, cultivar_id, decision_type,
                          stage, review_state, candidate_lineage_id, confidence, decision_value,
                          created_by, created_at, context_contract_version,
                          agronomic_context_snapshot_id, field_historical_context_snapshot_id,
                          feature_manifest_id, feature_manifest_hash, vegetation_snapshot_id
                   FROM decision_record WHERE tenant_id=$1::uuid AND decision_id=$2""",
                tenant_id,
                decision_id,
            )
            if not decision:
                return {"status": "not_found"}
            d = dict(decision)
            d["decision_value"] = _jsonish(d.get("decision_value"))
            d["created_at"] = _iso(d["created_at"])

            context = None
            if d["agronomic_context_snapshot_id"]:
                row = await conn.fetchrow(
                    """SELECT snapshot_id, field_id, season_id, as_of_time, schema_version,
                              composer_version, context, content_hash, created_by, created_at
                       FROM decision_agronomic_context_snapshots
                       WHERE tenant_id=$1::uuid AND snapshot_id=$2""",
                    tenant_id,
                    d["agronomic_context_snapshot_id"],
                )
                if row:
                    context = dict(row)
                    context["context"] = _jsonish(context["context"])
                    context["as_of_time"] = _iso(context["as_of_time"])
                    context["created_at"] = _iso(context["created_at"])

            historical = None
            if d["field_historical_context_snapshot_id"]:
                row = await conn.fetchrow(
                    """SELECT historical_snapshot_id, field_id, season_id, as_of_time, history_from,
                              history_to, manifest_version, history, content_hash, created_at
                       FROM decision_field_historical_context_snapshots
                       WHERE tenant_id=$1::uuid AND historical_snapshot_id=$2""",
                    tenant_id,
                    d["field_historical_context_snapshot_id"],
                )
                if row:
                    historical = dict(row)
                    historical["history"] = _jsonish(historical["history"])
                    for k in ("as_of_time", "history_from", "history_to", "created_at"):
                        historical[k] = _iso(historical[k])

            manifest = None
            if d["feature_manifest_id"]:
                head = await conn.fetchrow(
                    """SELECT feature_manifest_id, field_id, as_of_time, decision_cutoff_time,
                              content_hash, created_at
                       FROM decision_feature_manifests
                       WHERE tenant_id=$1::uuid AND feature_manifest_id=$2""",
                    tenant_id,
                    d["feature_manifest_id"],
                )
                if head:
                    manifest = dict(head)
                    for k in ("as_of_time", "decision_cutoff_time", "created_at"):
                        manifest[k] = _iso(manifest[k])
                    entries = await conn.fetch(
                        """SELECT name, value, unit, source_service, source_snapshot_id,
                                  observed_at, available_at, quality_status, formula_version
                           FROM decision_feature_manifest_entries
                           WHERE tenant_id=$1::uuid AND feature_manifest_id=$2 ORDER BY name""",
                        tenant_id,
                        d["feature_manifest_id"],
                    )
                    manifest["entries"] = [
                        {
                            **dict(e),
                            "value": _jsonish(e["value"]),
                            "observed_at": _iso(e["observed_at"]),
                            "available_at": _iso(e["available_at"]),
                        }
                        for e in entries
                    ]
                    # the hash pinned ON the decision must match the manifest it points to —
                    # surface the comparison so tampering shows up in the UI, not just in triggers.
                    pin = d["feature_manifest_hash"]
                    digest = manifest["content_hash"]
                    manifest["hash_matches_decision"] = bool(
                        isinstance(pin, str)
                        and isinstance(digest, str)
                        and re.fullmatch(r"[0-9a-fA-F]{64}", pin)
                        and re.fullmatch(r"[0-9a-fA-F]{64}", digest)
                        and pin.lower() == digest.lower()
                    )

            vegetation = None
            if d["vegetation_snapshot_id"]:
                row = await conn.fetchrow(
                    """SELECT snapshot_id, field_id, season_id, contract_version, snapshot_hash,
                              acquisition_at, data_available_at, quality_gate, created_at
                       FROM decision_vegetation_snapshots
                       WHERE tenant_id=$1::uuid AND snapshot_id=$2""",
                    tenant_id,
                    d["vegetation_snapshot_id"],
                )
                if row:
                    vegetation = dict(row)
                    vegetation["quality_gate"] = _jsonish(vegetation["quality_gate"])
                    for k in ("acquisition_at", "data_available_at", "created_at"):
                        vegetation[k] = _iso(vegetation[k])

            bound = d["context_contract_version"] not in (None, "", "legacy_unbound")
            return {
                "status": "ok",
                "authoritative": True,
                "persisted": True,
                "read_only": True,
                "decision": d,
                "context_snapshot": context,
                "historical_snapshot": historical,
                "feature_manifest": manifest,
                "vegetation_snapshot": vegetation,
                "evidence_complete": bool(
                    bound
                    and context
                    and historical
                    and manifest
                    and manifest.get("entries") is not None
                    and manifest["hash_matches_decision"]
                    and (not d["vegetation_snapshot_id"] or vegetation is not None)
                ),
            }
    finally:
        await conn.close()


async def _referral_crop_matches(conn: Any, tenant_id: str, payload: Any, context: dict) -> bool:
    """Match both identities against immutable evidence, including summary-only crop groups."""
    crop = context.get("crop")
    if not isinstance(crop, dict) or crop.get("quality", "verified") != "verified":
        return False
    entries = await conn.fetch(
        """SELECT name, value, quality_status FROM decision_feature_manifest_entries
           WHERE tenant_id=$1::uuid AND feature_manifest_id=$2
             AND name IN ('crop_id', 'cultivar_id')""",
        tenant_id,
        payload.feature_manifest_id,
    )
    identities = {key: crop[key] for key in ("crop_id", "cultivar_id") if key in crop}
    for entry in entries:
        key = entry["name"]
        value = _jsonish(entry["value"])
        if entry["quality_status"] != "verified" or identities.get(key, value) != value:
            return False
        identities[key] = value
    return all(
        isinstance(identities.get(key), str)
        and identities[key].strip()
        and identities[key] == getattr(payload, key, None)
        for key in ("crop_id", "cultivar_id")
    )


async def _validate_decision_context(
    conn: Any, *, tenant_id: str, field_id: str | None, payload: Any
) -> str | None:
    """Return a typed rejection reason, or None when the referenced context is valid."""
    season_id = getattr(payload, "season_id", None)
    snap = await conn.fetchrow(
        "SELECT field_id, season_id, content_hash, request_hash, context FROM decision_agronomic_context_snapshots WHERE tenant_id=$1::uuid AND snapshot_id=$2",
        tenant_id,
        payload.agronomic_context_snapshot_id,
    )
    if not snap:
        return "unknown_agronomic_context_snapshot"
    if field_id and snap["field_id"] != field_id:
        return "context_field_mismatch"
    if season_id and snap["season_id"] and season_id != snap["season_id"]:
        return "context_season_mismatch"
    hist = await conn.fetchrow(
        "SELECT field_id, season_id, content_hash, request_hash FROM decision_field_historical_context_snapshots WHERE tenant_id=$1::uuid AND historical_snapshot_id=$2",
        tenant_id,
        payload.field_historical_context_snapshot_id,
    )
    if not hist:
        return "unknown_historical_context_snapshot"
    if field_id and hist["field_id"] != field_id:
        return "history_field_mismatch"
    if season_id and hist["season_id"] and season_id != hist["season_id"]:
        return "history_season_mismatch"
    manif = await conn.fetchrow(
        "SELECT field_id, content_hash, request_hash, decision_cutoff_time FROM decision_feature_manifests WHERE tenant_id=$1::uuid AND feature_manifest_id=$2",
        tenant_id,
        payload.feature_manifest_id,
    )
    if not manif:
        return "unknown_feature_manifest"
    if manif["field_id"] != snap["field_id"]:
        return "manifest_field_mismatch"
    context = _jsonish(snap["context"])
    soil_issues = _soil_identity_violations(
        context.get("soil"),
        tenant_id=tenant_id,
        field_id=snap["field_id"],
        cutoff=manif["decision_cutoff_time"],
    )
    if soil_issues:
        return soil_issues[0]["code"]
    claimed_hash = getattr(payload, "feature_manifest_hash", None)
    if claimed_hash and claimed_hash.lower() != str(manif["content_hash"]).lower():
        return "feature_manifest_hash_mismatch"
    if getattr(payload, "decision_type", None) == "remote_sensing_diagnosis_referral":
        if not await _referral_crop_matches(conn, tenant_id, payload, context):
            return "referral_crop_mismatch"
    trio_hash = _stable_hash(
        {
            "ctx": snap["content_hash"],
            "hist": hist["content_hash"],
            "manifest": manif["content_hash"],
        }
    )
    # Pre-038 immutable component rows remember the whole request that first created
    # them. That digest is sufficient evidence of this exact trio. Where new submissions
    # only reused old components, the explicit composition receipt carries the proof.
    legacy_proof = (
        payload.agronomic_context_snapshot_id == "agctx_" + snap["content_hash"][:20]
        and payload.field_historical_context_snapshot_id == "fhist_" + hist["content_hash"][:20]
        and payload.feature_manifest_id == "fmanif_" + manif["content_hash"][:20]
        and trio_hash in (snap["request_hash"], hist["request_hash"], manif["request_hash"])
    )
    if not legacy_proof:
        if not await conn.fetchval(
            """SELECT EXISTS (SELECT 1 FROM decision_context_compositions WHERE tenant_id=$1::uuid
               AND snapshot_id=$2 AND historical_snapshot_id=$3 AND feature_manifest_id=$4
               AND request_hash=$5)""",
            tenant_id,
            payload.agronomic_context_snapshot_id,
            payload.field_historical_context_snapshot_id,
            payload.feature_manifest_id,
            trio_hash,
        ):
            return "context_composition_mismatch"
    return None


async def _validate_vegetation_reference(
    conn: Any,
    *,
    tenant_id: str,
    field_id: str | None,
    season_id: str | None,
    snapshot_id: str,
    manifest_id: str | None,
    require_executable: bool,
) -> str | None:
    """Typed check for the optional immutable vegetation-evidence reference (AC-6)."""
    row = await conn.fetchrow(
        """SELECT v.field_id, v.season_id, v.quality_gate, v.acquisition_at, v.data_available_at,
                  LEAST(now(), m.decision_cutoff_time) AS cutoff
           FROM decision_vegetation_snapshots v
           LEFT JOIN decision_feature_manifests m ON m.tenant_id=v.tenant_id AND m.feature_manifest_id=$3
           WHERE v.tenant_id=$1::uuid AND v.snapshot_id=$2""",
        tenant_id,
        snapshot_id,
        manifest_id,
    )
    if not row:
        return "unknown_vegetation_snapshot"
    if field_id and row["field_id"] != field_id:
        return "vegetation_field_mismatch"
    if season_id and row["season_id"] and season_id != row["season_id"]:
        return "vegetation_season_mismatch"
    if row["acquisition_at"] > row["data_available_at"] or row["data_available_at"] > row["cutoff"]:
        return "vegetation_unavailable_at_cutoff"
    gate = _jsonish(row["quality_gate"])
    if require_executable and (
        not isinstance(gate, dict)
        or gate.get("executable") is not True
        or gate.get("passed") is False
    ):
        return "vegetation_not_executable"
    return None


async def latest_vegetation_snapshot(
    *, tenant_id: str, field_id: str, season_id: str | None, available_before: datetime
) -> dict[str, Any]:
    """AC-6 read: the newest vegetation snapshot for this field (and season, when the snapshot
    names one) whose data was available at or before the decision cutoff.

    Point-in-time by construction: a snapshot published after the cutoff is never returned, so
    a producer cannot bind evidence it could not have seen. Read-only; the quality gate is
    returned as stored and judged by the caller."""
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            row = await conn.fetchrow(
                """SELECT snapshot_id, field_id, season_id, contract_version, snapshot_hash,
                          acquisition_at, data_available_at, quality_gate
                   FROM decision_vegetation_snapshots
                   WHERE tenant_id=$1::uuid AND field_id=$2
                     AND ($3::text IS NULL OR season_id IS NULL OR season_id=$3)
                     AND data_available_at <= $4
                   ORDER BY data_available_at DESC, acquisition_at DESC, snapshot_id
                   LIMIT 1""",
                tenant_id,
                field_id,
                season_id,
                available_before,
            )
    finally:
        await conn.close()
    if not row:
        return {"status": "not_found"}
    out = dict(row)
    out["quality_gate"] = _jsonish(out["quality_gate"])
    for k in ("acquisition_at", "data_available_at"):
        out[k] = _iso(out[k])
    return {"status": "ok", **out}


async def _canonical_snapshot_id(
    conn: Any, *, table: str, hash_column: str, tenant_id: str, digest: str
) -> str:
    """Resolve the canonical (existing) snapshot for a content hash after an idempotent replay."""
    row = await conn.fetchrow(
        f"SELECT snapshot_id FROM {table} WHERE tenant_id=$1::uuid AND {hash_column}=$2",  # noqa: S608 — table/column are internal constants
        tenant_id,
        digest,
    )
    if not row:
        raise RuntimeError(f"snapshot persistence failed for {table}")
    return str(row["snapshot_id"])


async def persist_vegetation_snapshot(
    *, tenant_id: str, payload: Any, snapshot_id: str
) -> dict[str, Any]:
    """AC-6: immutable, content-addressed vegetation evidence. Hash replay returns the
    canonical existing snapshot (created=False) — truly idempotent, never a duplicate row."""
    if payload.data_available_at < payload.acquisition_at:
        raise ValueError("data_available_at must be >= acquisition_at")
    if not isinstance(snapshot_id, str) or not VEGETATION_SNAPSHOT_ID_RE.fullmatch(snapshot_id):
        raise ValueError("invalid_snapshot_id")
    import asyncpg  # lazy like _connect(): only reachable when SoR/asyncpg is available

    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant_id)
            # snapshot_id is the table's global primary key while RLS hides other tenants' rows:
            # a named id already used by different evidence (this tenant's or another's) used to
            # surface as an unhandled unique violation (500). It is a named 409 now, with the same
            # answer whether the holder is this tenant or another, so it does not say which
            # tenant holds the id and returns none of its data. It still reveals that a
            # producer-named veg_ id exists somewhere (as the 500 did before): producer-chosen
            # names can be guessed. Server-minted ids (veg_ + uuid4().hex[:20]: about 74 random
            # bits, as 6 of those 80 are uuid4's fixed version and variant bits) cannot.
            try:
                row = await conn.fetchrow(
                    """
                    INSERT INTO decision_vegetation_snapshots
                      (snapshot_id, tenant_id, field_id, season_id, contract_version, snapshot_hash,
                       acquisition_at, data_available_at, quality_gate, feature_manifest, payload)
                    VALUES ($1,$2::uuid,$3,$4,$5,$6,$7,$8,$9::jsonb,$10::jsonb,$11::jsonb)
                    ON CONFLICT (tenant_id, snapshot_hash) DO NOTHING
                    RETURNING snapshot_id
                    """,
                    snapshot_id,
                    tenant_id,
                    payload.field_id,
                    payload.season_id,
                    payload.contract_version,
                    payload.snapshot_hash,
                    payload.acquisition_at,
                    payload.data_available_at,
                    _json(payload.quality_gate),
                    _json(payload.feature_manifest),
                    _json(payload.payload),
                )
            except asyncpg.exceptions.UniqueViolationError as exc:
                raise SnapshotIdConflict("snapshot_id_conflict") from exc
            canonical = (
                str(row["snapshot_id"])
                if row
                else await _canonical_snapshot_id(
                    conn,
                    table="decision_vegetation_snapshots",
                    hash_column="snapshot_hash",
                    tenant_id=tenant_id,
                    digest=payload.snapshot_hash,
                )
            )
        return {"snapshot_id": canonical, "created": canonical == snapshot_id}
    finally:
        await conn.close()


async def register_runtime_worker_tenant(
    *, worker_id: str, created_by: str, payload: Any
) -> dict[str, Any]:
    """WX-12 multitenancy: operator registration of a worker→tenant authorization.

    Forensic hardening (audit F-02): commands land in an APPEND-ONLY ledger keyed by
    (worker, idempotency_key); the mapping row is a derived projection with a monotonic
    revision. A delayed retry of an OLD command replays its original outcome WITHOUT
    mutating the projection — a stale "enable" can never resurrect a later revocation.
    """
    data = payload.model_dump() if hasattr(payload, "model_dump") else vars(payload)
    req_hash = _stable_hash({"worker_id": worker_id, **data})
    conn = await _connect()
    try:
        async with conn.transaction():
            await conn.execute(
                "SELECT set_config('app.current_tenant', $1, true)", payload.tenant_id
            )
            # 037: (worker_id, idempotency_key) is unique ACROSS tenants, so the replay
            # lookup must see this worker's commands for every tenant. The worker-scoped
            # policy grants that read only under app.current_worker; without it a key
            # reused for another tenant is invisible and the insert below raises a
            # UniqueViolation (500) instead of the 409 conflict. Writes stay tenant-bound.
            await conn.execute("SELECT set_config('app.current_worker', $1, true)", worker_id)
            prior = await conn.fetchrow(
                "SELECT * FROM decision_runtime_worker_tenant_commands"
                " WHERE worker_id=$1 AND idempotency_key=$2",
                worker_id,
                payload.idempotency_key,
            )
            if prior:
                if prior["request_hash"] != req_hash:
                    return {"status": "conflict", "reason": "idempotency_key_payload_mismatch"}
                # replay of the ORIGINAL command: report what it did back then; the current
                # projection (which may have moved on) is deliberately untouched.
                return {
                    "status": "ok",
                    "replay": True,
                    "command_id": prior["command_id"],
                    "enabled": prior["requested_enabled"],
                    "revision": prior["resulting_revision"],
                }
            # serialize concurrent commands for the same pair on the projection row.
            current = await conn.fetchrow(
                "SELECT registration_id, revision FROM decision_runtime_worker_tenants"
                " WHERE worker_id=$1 AND tenant_id=$2::uuid FOR UPDATE",
                worker_id,
                payload.tenant_id,
            )
            next_revision = (current["revision"] + 1) if current else 1
            rid = "wt_" + _stable_hash({"w": worker_id, "t": payload.tenant_id})[:20]
            await conn.execute(
                """INSERT INTO decision_runtime_worker_tenants
                   (registration_id, worker_id, tenant_id, enabled, created_by,
                    idempotency_key, request_hash, revision)
                   VALUES ($1, $2, $3::uuid, $4, $5, $6, $7, $8)
                   ON CONFLICT (worker_id, tenant_id) DO UPDATE SET
                     enabled = EXCLUDED.enabled,
                     created_by = EXCLUDED.created_by,
                     idempotency_key = EXCLUDED.idempotency_key,
                     request_hash = EXCLUDED.request_hash,
                     revision = EXCLUDED.revision,
                     updated_at = now()""",
                rid,
                worker_id,
                payload.tenant_id,
                bool(payload.enabled),
                created_by,
                payload.idempotency_key,
                req_hash,
                next_revision,
            )
            cmd_id = "wtc_" + _stable_hash({"w": worker_id, "k": payload.idempotency_key})[:20]
            await conn.execute(
                """INSERT INTO decision_runtime_worker_tenant_commands
                   (command_id, worker_id, tenant_id, requested_enabled, created_by,
                    idempotency_key, request_hash, resulting_revision)
                   VALUES ($1, $2, $3::uuid, $4, $5, $6, $7, $8)""",
                cmd_id,
                worker_id,
                payload.tenant_id,
                bool(payload.enabled),
                created_by,
                payload.idempotency_key,
                req_hash,
                next_revision,
            )
            await emit_outbox_event(
                conn,
                tenant_id=payload.tenant_id,
                event_type="RUNTIME_WORKER_TENANT_REGISTERED",
                aggregate_type="decision_runtime_worker_tenant_commands",
                aggregate_id=cmd_id,
                payload={
                    "worker_id": worker_id,
                    "enabled": bool(payload.enabled),
                    "created_by": created_by,
                    "revision": next_revision,
                },
            )
            return {
                "status": "ok",
                "replay": False,
                "command_id": cmd_id,
                "registration_id": rid,
                "enabled": bool(payload.enabled),
                "revision": next_revision,
            }
    finally:
        await conn.close()


async def list_worker_tenants(*, worker_id: str) -> dict[str, Any]:
    """Server-side tenant discovery for an authenticated worker (no free header picking)."""
    conn = await _connect()
    try:
        async with conn.transaction():
            # 037: this table is worker-partitioned, not tenant-partitioned. The caller has
            # already verified the worker identity (WORKER-IDENTITY-BINDING); binding it here
            # lets the policy return this worker's registrations across all tenants, and
            # only this worker's.
            await conn.execute("SELECT set_config('app.current_worker', $1, true)", worker_id)
            rows = await conn.fetch(
                "SELECT tenant_id, enabled FROM decision_runtime_worker_tenants WHERE worker_id=$1 ORDER BY tenant_id",
                worker_id,
            )
        return {
            "worker_id": worker_id,
            "registered": bool(rows),
            "tenants": [str(r["tenant_id"]) for r in rows if r["enabled"]],
        }
    finally:
        await conn.close()


def strict_worker_tenants_enabled() -> bool:
    """Forensic F-01: production must be fail-closed — an UNKNOWN worker gets NOTHING.

    Staged enforcement flag (same idiom as the SoR flip and
    DECISION_REQUIRE_AGRONOMIC_CONTEXT): default off preserves the legacy env-pinned
    single-worker installs; the operator production checklist turns it on, after which
    an unregistered worker_id is denied every tenant instead of allowed all of them.
    """
    return os.getenv("DECISION_STRICT_WORKER_TENANTS", "").strip().lower() in {
        "1",
        "true",
        "yes",
        "on",
    }


async def worker_tenant_authorized(*, worker_id: str, tenant_id: str) -> bool:
    """Partitioning rule. Strict mode (production): only a registered+enabled mapping
    passes — unknown workers are DENIED (fail-closed). Legacy mode (default, staged):
    an unregistered worker keeps the env-pinned behavior; once ANY registration exists
    for the worker, only its enabled tenants pass."""
    conn = await _connect()
    try:
        async with conn.transaction():
            # 037 fail-closed invariant: the "registered at all?" probe is cross-tenant, so
            # it MUST run under the worker binding. Under a tenant-only binding it would see
            # nothing for a worker registered elsewhere and fall into the legacy allow branch
            # (any worker, any tenant). Bound to the worker, a registered worker is always
            # found and only its own enabled tenants pass.
            await conn.execute("SELECT set_config('app.current_worker', $1, true)", worker_id)
            registered = await conn.fetchval(
                "SELECT 1 FROM decision_runtime_worker_tenants WHERE worker_id=$1 LIMIT 1",
                worker_id,
            )
            if not registered:
                return not strict_worker_tenants_enabled()
            allowed = await conn.fetchval(
                "SELECT 1 FROM decision_runtime_worker_tenants WHERE worker_id=$1 AND tenant_id=$2::uuid AND enabled",
                worker_id,
                tenant_id,
            )
            return bool(allowed)
    finally:
        await conn.close()
