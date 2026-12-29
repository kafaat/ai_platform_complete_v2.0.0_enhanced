"""How old advice may be when it is acted on, as the farm set it (ADR-0064).

Beside the deployment's own limit (``ADVICE_RECEIPT_MAX_AGE_SECONDS``, ADR-0055): both hold, so a
farm can only shorten. decision-service knows what is being done and the platform knows the farm's
settings, so the first names the operations in the question it already asks before an execution.
"""

from __future__ import annotations

from collections.abc import Mapping
from datetime import UTC, datetime, timedelta
from typing import Any

FARM_AGE_REFUSED = "advice_older_than_farm_limit"
OPERATIONS_KEY = "operations"
#: Until when the farm's own limit lets this advice be acted on: the platform signs it beside its
#: word on the field, and decision-service keeps it with the request and asks it at the claim.
VALID_UNTIL_KEY = "advice_valid_until"
_NAMING_KEYS = ("decision_type", "action_type", "operation_type", "category")


def named_operations(*sources: Any) -> list[dict[str, str]]:
    """What the sources say is being done, where ``_age_limit`` looks for it, once each."""
    todo, found = [s for s in sources if isinstance(s, Mapping)], []
    for source in todo:
        todo += [source[k] for k in ("sent", "stored", "beside") if isinstance(source.get(k), dict)]
        for key in _NAMING_KEYS:
            named = source.get(key)
            if named not in (None, "") and (entry := {key: str(named)[:100]}) not in found:
                found.append(entry)
    return found


def _limit_seconds(limits_hours: Mapping[str, float], operations: Any) -> int | None:
    """The farm's limit for ``operations``, or ``None`` when it set none for them.

    An operation that nobody named is held to the shortest of the farm's limits. One whose own
    limit the farm did not set is held to none: a value for another kind says nothing about it.
    """
    from shared.agronomy.agronomic_settings import advice_age_keys
    from shared.ai.advice_audit_receipt import _age_limit

    if not limits_hours:
        return None
    unset = 10**6  # hours: over a century
    seconds = {kind: int(limits_hours.get(kind, unset) * 3600) for kind in advice_age_keys()}
    if not isinstance(operations, list) or not operations:
        operations = [{"operation_type": "unnamed"}]
    limit = _age_limit(seconds, *operations)
    return None if limit >= unset * 3600 else limit


def farm_age_end(
    limits_hours: Mapping[str, float], operations: Any, occurred_at: datetime
) -> datetime | None:
    """The last moment at which the farm lets advice given at ``occurred_at`` be acted on for
    ``operations``, or ``None`` when it set no limit for them."""
    limit = _limit_seconds(limits_hours, operations)
    return None if limit is None else occurred_at + timedelta(seconds=limit)


def farm_age_refusal(
    limits_hours: Mapping[str, float], operations: Any, occurred_at: datetime
) -> str | None:
    """Why advice given at ``occurred_at`` is too old for ``operations``, or ``None``. The reason
    ends with the limit in hours, for the person who is refused: ``…:24``."""
    from shared.ai.advice_audit_receipt import CLOCK_SKEW_S

    limit = _limit_seconds(limits_hours, operations)
    if limit is None:
        return None
    age = (datetime.now(UTC) - occurred_at).total_seconds()
    return f"{FARM_AGE_REFUSED}:{limit / 3600:.4g}" if age > limit or age < -CLOCK_SKEW_S else None


FARM_DEADLINE_KEY = "advice_farm_deadline"
FARM_POLICY = "farm-at-request-v1"


def farm_deadline(limits_hours: Mapping[str, float], operations: Any, occurred_at: datetime) -> str:
    """Distinguish a signed absence of a farm limit from no check by the platform."""
    until = farm_age_end(limits_hours, operations, occurred_at)
    return "unlimited" if until is None else until.astimezone(UTC).isoformat()


def request_binding(payload: Mapping[str, Any]) -> str:
    """Bind the signed age answer to the operation and target that prompted it."""
    import hashlib
    import json

    keys = ("target_type", "target_id", "operation_type", "command_payload", "idempotency_key")
    values = [payload.get(k, {} if k == "command_payload" else None) for k in keys]
    return hashlib.sha256(json.dumps(values, sort_keys=True, allow_nan=False).encode()).hexdigest()
