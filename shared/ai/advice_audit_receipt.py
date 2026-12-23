"""Advice that enters a governed decision carries an owner-verified audit receipt (ADR-0055).

Owner policy (Decision Integrity, 2026-12-23): general chat and read-only advice may answer when
the audit event could not be persisted, with the audit status shown. Advice that enters a
governed decision, approval, irrigation, fertilization or execution workflow must cite a
persisted audit event, and the citation is checked at the owner, not taken from the client.

This module is the pure contract shared by both boundaries:

* ``sahool-platform`` owns the ``events`` table. It resolves a cited receipt id against the
  persisted ``AI_SUGGESTION`` event of the same tenant and field and writes the result, the
  *stamp*, into the record it forwards (``internal_service.bind_advice_receipt``).
* ``decision-service`` refuses an advice-derived decision or dispatch that reaches it without
  that stamp, or with a stamp for another receipt, tenant or field (``check_stamped_receipt``).

A decision that does not cite advice is not affected. No function here does I/O.
"""

from __future__ import annotations

import re
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

SCHEMA = "sahool.advice_audit_receipt.v1"
VERIFIER = "sahool-platform"
EVENT_TYPE = "ai.suggestion.generated"
# The service actor the platform records advice events under (internal_service.py).
ADVICE_EVENT_ACTOR = "service:ai_agronomist"
ADVICE_RUNTIME = "ai_agronomist"

# A caller cites advice with the receipt id the advisor returned (``audit_event.receipt_id``).
RECEIPT_ID_KEY = "advice_receipt_id"
# The owner-written verification block. A client value under this key is never trusted: the
# platform overwrites it, and decision-service accepts only a block that matches the citation.
RECEIPT_KEY = "advice_audit_receipt"
EVIDENCE_REF_PREFIX = "ai_advice:"
ADVISOR_PRODUCERS = frozenset({"ai_agronomist", "ai-agronomist", ADVICE_EVENT_ACTOR})

REQUIRED = "ADVICE_AUDIT_RECEIPT_REQUIRED"
UNVERIFIED = "ADVICE_AUDIT_RECEIPT_UNVERIFIED"
UNAVAILABLE = "ADVICE_AUDIT_RECEIPT_UNAVAILABLE"

_HEX64 = re.compile(r"[a-f0-9]{64}\Z")


class AdviceReceiptRefused(Exception):
    """The record cites advice without a receipt the owner verified. Never a server error."""

    def __init__(self, code: str, reason: str, *, status_code: int = 422) -> None:
        super().__init__(f"{code}:{reason}")
        self.code = code
        self.reason = reason
        self.status_code = status_code

    def detail(self) -> dict[str, str]:
        return {"code": self.code, "reason": self.reason}


@dataclass(frozen=True)
class AdviceCitation:
    cited: bool
    receipt_id: str | None = None


def _producer(provenance: Any) -> tuple[bool, set[str]]:
    if not isinstance(provenance, Mapping):
        return False, set()
    cited = str(provenance.get("producer_id") or "").strip() in ADVISOR_PRODUCERS
    ids: set[str] = set()
    for ref in provenance.get("evidence_refs") or []:
        if isinstance(ref, str) and ref.startswith(EVIDENCE_REF_PREFIX):
            cited = True
            ids.add(ref[len(EVIDENCE_REF_PREFIX) :].strip())
    return cited, ids


def advice_citation(
    carrier: Mapping[str, Any] | None,
    *,
    created_by: str | None = None,
    provenance: Mapping[str, Any] | None = None,
) -> AdviceCitation:
    """Whether a decision value / dispatch command derives from advice, and the receipt it cites.

    Advice derivation is declared by any one of: a cited ``advice_receipt_id``; a
    ``advice_audit_receipt`` block; ``decision_provenance.producer_id`` naming the advisor; an
    ``ai_advice:<receipt>`` evidence ref; or the advisor as ``created_by``. Two different
    receipts in one record are refused: a decision cites the advice it was made from.
    """
    value = carrier if isinstance(carrier, Mapping) else {}
    cited = False
    ids: set[str] = set()
    if value.get(RECEIPT_ID_KEY) is not None:
        cited = True
        ids.add(str(value.get(RECEIPT_ID_KEY)).strip())
    block = value.get(RECEIPT_KEY)
    if block is not None:
        cited = True
    for prov in (value.get("decision_provenance"), provenance):
        by_producer, refs = _producer(prov)
        cited = cited or by_producer
        ids |= refs
    if str(created_by or "").strip() in ADVISOR_PRODUCERS:
        cited = True
    ids.discard("")
    if len(ids) > 1:
        raise AdviceReceiptRefused(UNVERIFIED, "ambiguous_receipt")
    if not ids and cited and isinstance(block, Mapping) and block.get("event_id"):
        # Only a stamp: decision-service still checks it matches nothing else (see below).
        ids.add(str(block["event_id"]))
    return AdviceCitation(cited=cited, receipt_id=next(iter(ids), None))


def require_receipt_id(citation: AdviceCitation) -> str:
    """The canonical receipt id of an advice-derived record, or the refusal."""
    if not citation.receipt_id:
        raise AdviceReceiptRefused(REQUIRED, "receipt_id_missing")
    try:
        return str(UUID(citation.receipt_id))
    except (ValueError, AttributeError, TypeError) as exc:
        raise AdviceReceiptRefused(UNVERIFIED, "malformed_receipt_id") from exc


def canonical_tenant(value: Any) -> str:
    try:
        return str(UUID(str(value)))
    except (ValueError, TypeError):
        return str(value or "")


def stamp(
    *,
    event_id: str,
    tenant_id: str,
    field_id: str | None,
    payload_hash: str,
    occurred_at: str,
    advisory_validation_status: str | None,
) -> dict[str, Any]:
    """The owner's verification block. Deterministic, so a retried decision keeps its digest."""
    return {
        "schema": SCHEMA,
        "verified_by": VERIFIER,
        "event_type": EVENT_TYPE,
        "event_id": str(UUID(str(event_id))),
        "tenant_id": canonical_tenant(tenant_id),
        "field_id": field_id or None,
        "payload_hash": payload_hash,
        "occurred_at": occurred_at,
        "advisory_validation_status": advisory_validation_status,
    }


def check_stamped_receipt(
    carrier: Mapping[str, Any] | None,
    *,
    tenant_id: str,
    field_id: str | None,
    created_by: str | None = None,
) -> AdviceCitation:
    """decision-service boundary: an advice-derived record must carry the owner's matching stamp.

    The owner lookup happened at the platform (the events owner); this checks the stamp reached
    the system of record for this receipt, tenant and field. Not advice-derived: unchanged.
    """
    citation = advice_citation(carrier, created_by=created_by)
    if not citation.cited:
        return citation
    receipt_id = require_receipt_id(citation)
    block = (carrier or {}).get(RECEIPT_KEY)
    if not isinstance(block, Mapping):
        raise AdviceReceiptRefused(REQUIRED, "owner_verification_missing")
    if (
        block.get("schema") != SCHEMA
        or block.get("verified_by") != VERIFIER
        or block.get("event_type") != EVENT_TYPE
        or not isinstance(block.get("payload_hash"), str)
        or not _HEX64.match(block["payload_hash"])
    ):
        raise AdviceReceiptRefused(UNVERIFIED, "not_owner_verified")
    if str(block.get("event_id")) != receipt_id:
        raise AdviceReceiptRefused(UNVERIFIED, "receipt_mismatch")
    if canonical_tenant(block.get("tenant_id")) != canonical_tenant(tenant_id):
        raise AdviceReceiptRefused(UNVERIFIED, "tenant_mismatch")
    if (block.get("field_id") or None) != (field_id or None):
        raise AdviceReceiptRefused(UNVERIFIED, "field_mismatch")
    return citation
