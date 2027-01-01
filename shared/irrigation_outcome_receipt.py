"""Short-lived Platform attestation for one metered fixed-block outcome.

The decision owner reconstructs the binding from its own request and delivery.
No broker receipt, caller snapshot or generic service token can issue this proof.
"""

import hmac
import json
import math
import os
import re
import time


def _key() -> bytes | None:
    key = os.getenv("IRRIGATION_OUTCOME_SIGNING_KEY", "").strip().encode()
    return key if len(key) >= 32 else None


def enabled() -> bool:
    return _key() is not None


def _signature(key, binding, evidence):
    message = json.dumps(
        [binding, evidence], sort_keys=True, separators=(",", ":"), allow_nan=False
    )
    return hmac.digest(key, b"sahool.irrigation.outcome.v1\0" + message.encode(), "sha256").hex()


def open_wire_id(command, request_id):
    """Match the actuator's OPEN identity, including pre-existing envelope keys."""
    raw = command if isinstance(command, dict) else {}
    inner = raw.get("payload") if isinstance(raw.get("payload"), dict) else {}
    return str(inner.get("idempotency_key") or raw.get("idempotency_key") or request_id)


def binding(
    *, tenant_id, field_id, season_id, device_id, request_id, wire_id, verified_by, request
):
    return {
        "tenant": str(tenant_id),
        "field": field_id,
        "season": season_id,
        "device": device_id,
        "execution_request": request_id,
        "wire_id": wire_id,
        "verified_by": verified_by,
        "plan": request["execution_plan_id"],
        "authorization": request["dispatch_authorization_id"],
        "decision": request["decision_id"],
        "receipt": request["receipt_id"],
        "snapshot": request["evidence_snapshot_id"],
        "idempotency": request["idempotency_key"],
    }


def issue(scope, *, ack_digest, truth_digest, volume_m3):
    key = _key()
    if not key:
        return None
    evidence = {
        "issued_at": int(time.time()),
        "ack": ack_digest,
        "truth": truth_digest,
        "measured_m3": volume_m3,
    }
    return {**evidence, "signature": _signature(key, scope, evidence)}


def matches(scope, proof, *, actual, metrics) -> bool:
    key = _key()
    if not key or not isinstance(proof, dict) or not all(scope.values()):
        return False
    evidence = dict(proof)
    signature = evidence.pop("signature", None)
    if set(evidence) != {"issued_at", "ack", "truth", "measured_m3"}:
        return False
    if not all(
        isinstance(v, str) and re.fullmatch("[0-9a-f]{64}", v)
        for v in (signature, evidence["ack"], evidence["truth"])
    ):
        return False
    issued = evidence["issued_at"]
    if type(issued) is not int or not 0 <= int(time.time()) - issued <= 60:
        return False
    volume = evidence["measured_m3"]
    if (
        metrics != {}
        or not isinstance(actual, dict)
        or set(actual) != {"m3"}
        or any(type(v) not in (int, float) or not 0 < v < math.inf for v in (volume, actual["m3"]))
        or actual["m3"] != volume
    ):
        return False
    return hmac.compare_digest(signature, _signature(key, scope, evidence))
