"""Approval and evidence checks for reviewed stress observations, independent of storage."""

import hashlib
import json
import os
from datetime import UTC, datetime
from pathlib import Path


def approvals_on_server():
    """Read current grants for every operation so revocations take effect immediately."""
    path = os.getenv("SAHOOL_STRESS_APPROVALS_FILE")
    if not path:
        return {}
    grants = json.loads(Path(path).read_bytes())
    if not isinstance(grants, dict):
        raise ValueError("invalid approval registry")
    return grants


def approval_for(grants, digest, scope):
    """Bind approval to the same observation scope at import and on historical reads."""
    grant = grants.get(digest)
    if not isinstance(grant, dict) or not str(grant.get("approval_id") or "").strip():
        return None
    for key in ("tenant_id", "field_id", "season_id", "source_service", "product_version"):
        value = scope.get(key)
        if not isinstance(value, str) or not value.strip() or value != grant.get(key):
            return None
    return grant["approval_id"]


def approved_product(raw):
    digest = hashlib.sha256(raw).hexdigest()
    grants = approvals_on_server()
    if digest not in grants:
        raise PermissionError("unapproved product")
    product = json.loads(raw)
    if not isinstance(product, dict):
        raise ValueError("invalid product")
    approval = approval_for(grants, digest, product)
    if approval is None:
        raise PermissionError("approval scope mismatch")
    if (
        product.get("quality_status") != "final"
        or product.get("partial", False) is not False
        or product.get("unit") != "ratio"
        or product.get("kind") != "observation"
    ):
        raise ValueError("requires a complete final observed ratio")
    return product, digest, approval


def _observed(value):
    at = datetime.fromisoformat(value)
    if at.tzinfo is None or at > datetime.now(UTC):
        raise ValueError("requires timestamped historical evidence")
    return at.astimezone(UTC)


def observation_evidence(product):
    """Require one historical observation time and distinct references in a validated product."""
    at = _observed(product["observed_at"])
    if not isinstance(product["product_id"], str) or not product["product_id"].strip():
        raise ValueError("invalid product identifier")
    evidence = set()
    for item in product["stress_signals"]:
        key = item.get("evidence_id")
        if (
            not isinstance(key, str)
            or not key.strip()
            or key in evidence
            or item.get("unit", "ratio") != "ratio"
            or item.get("quality_status", "final") != "final"
            or _observed(item.get("observed_at", product["observed_at"])) != at
        ):
            raise ValueError("requires distinct, contemporaneous final evidence")
        evidence.add(key)
    return at, evidence
