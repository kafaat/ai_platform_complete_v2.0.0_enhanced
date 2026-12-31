"""Stable record IDs shared by the decision owner and candidate receipt consumers."""

from __future__ import annotations

import hashlib


def candidate_decision_id(tenant_id: str, lineage: str) -> str:
    """Return the persisted decision ID for a tenant's existing candidate lineage."""
    material = f"{tenant_id}:candidate:{lineage.strip()}"
    return "dec_" + hashlib.sha256(material.encode("utf-8")).hexdigest()[:24]
