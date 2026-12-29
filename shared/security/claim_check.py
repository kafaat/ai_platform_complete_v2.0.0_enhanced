"""Bind a read-only claim check to one field, one service, one tenant and one fresh request."""

import hashlib
import hmac
import os

SERVICE = "decision-claim"
HEADER = "X-Claim-Check"


def key() -> str:
    value = os.getenv("DECISION_CLAIM_AUTHORITY_KEY", "").strip()
    if len(value) < 32:
        raise ValueError("claim authority key unavailable")
    return value


def path_for(field: str, context: str) -> str:
    if not field or field in {".", ".."} or "/" in field or len(context) > 6144:
        raise ValueError("invalid claim scope")
    digest = hashlib.sha256(context.encode("ascii")).hexdigest()
    return f"/internal/fields/{field}/state?claim={digest}"


def proof(assertion: str, allowed: bool) -> str:
    message = f"claim-result-v1:{assertion}:{int(allowed)}"
    return hmac.new(key().encode(), message.encode(), "sha256").hexdigest()
