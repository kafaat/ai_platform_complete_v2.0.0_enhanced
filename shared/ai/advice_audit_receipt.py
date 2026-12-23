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

A citation counts wherever it is written: any depth, any letter case, and also beside the
carrier in body keys the model does not declare. A decision that declares no advice is not
affected, and advice the caller does not declare cannot be detected here. No function here
does I/O.
"""

from __future__ import annotations

import re
import unicodedata
from collections.abc import Mapping
from dataclasses import dataclass
from typing import Any
from uuid import UUID

from pydantic import BaseModel, PrivateAttr, model_validator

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
# Compared after ``_token``: letter case, separators and the ``service:`` prefix do not matter.
ADVISOR_PRODUCERS = frozenset(
    {
        "aiagronomist",
        "serviceaiagronomist",
        "sahoolaiagronomist",
        "servicesahoolaiagronomist",
    }
)
# The only outcome of the owner's validation that lets advice into a decision. ``None`` means the
# answer carried no model claims to validate (evidence only), which is accepted and stamped so.
VALIDATED = "verified"

REQUIRED = "ADVICE_AUDIT_RECEIPT_REQUIRED"
UNVERIFIED = "ADVICE_AUDIT_RECEIPT_UNVERIFIED"
UNAVAILABLE = "ADVICE_AUDIT_RECEIPT_UNAVAILABLE"

_HEX64 = re.compile(r"[a-f0-9]{64}\Z")
_EVIDENCE_REF = re.compile(r"(?i)(?<![a-z0-9])ai[_-]advice:\s*([^\s,;|\"'\[\](){}]*)")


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
    # Every field the record names, so a receipt cannot be checked for one and used for another.
    field_ids: frozenset[str] = frozenset()


class KeepsUndeclaredKeys(BaseModel):
    """A request model that remembers the body keys it does not declare.

    Pydantic drops them silently, so a citation written beside the carrier would be lost and the
    record stored as if it cited nothing. They are read only to look for a citation; the schema
    and the accepted bodies are unchanged.
    """

    _undeclared: dict[str, Any] = PrivateAttr(default_factory=dict)

    @model_validator(mode="wrap")
    @classmethod
    def _remember_undeclared(cls, data: Any, handler: Any) -> Any:
        model = handler(data)
        if isinstance(data, Mapping):
            model._undeclared = {k: v for k, v in data.items() if k not in cls.model_fields}
        return model

    @property
    def undeclared(self) -> dict[str, Any]:
        return self._undeclared


def _token(value: Any) -> str:
    text = unicodedata.normalize("NFKC", str(value)).casefold()
    return "".join(ch for ch in text if ch.isalnum())


_RECEIPT_ID_TOKEN = _token(RECEIPT_ID_KEY)
_RECEIPT_TOKEN = _token(RECEIPT_KEY)
_PRODUCER_TOKENS = frozenset({"producerid", "createdby"})
_FIELD_TOKENS = frozenset({"fieldid", "fieldids"})


def _canonical_id(value: Any) -> str:
    """A UUID in its canonical form; anything else unchanged, for the caller to refuse."""
    text = str(value).strip()
    try:
        return str(UUID(text))
    except ValueError:
        return text


def _scalars(value: Any) -> list[Any]:
    return list(value) if isinstance(value, list | tuple | set) else [value]


def advice_citation(
    carrier: Mapping[str, Any] | None,
    *,
    created_by: str | None = None,
    provenance: Mapping[str, Any] | None = None,
    beside: Mapping[str, Any] | None = None,
) -> AdviceCitation:
    """Whether a decision value / dispatch command derives from advice, and the receipt it cites.

    Advice derivation is declared by any one of: an ``advice_receipt_id``; an
    ``advice_audit_receipt`` block; a ``producer_id`` or ``created_by`` naming the advisor; or an
    ``ai_advice:<receipt>`` evidence ref. Each counts at any depth of ``carrier``, ``provenance``
    and ``beside`` (what the caller sent next to the carrier). Two different receipts in one
    record are refused: a decision cites the advice it was made from. So is a verification block
    anywhere but the carrier's top level, the one place the owner writes it.
    """
    value = carrier if isinstance(carrier, Mapping) else {}
    cited = _token(created_by or "") in ADVISOR_PRODUCERS
    ids: set[str] = set()
    fields: set[str] = set()
    block = value.get(RECEIPT_KEY)
    if block is not None:
        cited = True
    stack: list[Any] = [
        {k: v for k, v in value.items() if k != RECEIPT_KEY},
        provenance,
        beside,
    ]
    while stack:
        node = stack.pop()
        if isinstance(node, str):
            for ref in _EVIDENCE_REF.findall(unicodedata.normalize("NFKC", node)):
                cited = True
                ids.add(_canonical_id(ref))
        elif isinstance(node, Mapping):
            for key, item in node.items():
                token = _token(key)
                if token == _RECEIPT_TOKEN and item is not None:
                    raise AdviceReceiptRefused(UNVERIFIED, "unknown_receipt_position")
                if token == _RECEIPT_ID_TOKEN and item is not None:
                    cited = True
                    ids.update(_canonical_id(one) for one in _scalars(item))
                elif token in _PRODUCER_TOKENS and _token(item) in ADVISOR_PRODUCERS:
                    cited = True
                elif token in _FIELD_TOKENS:
                    fields.update(
                        str(one).strip() for one in _scalars(item) if isinstance(one, str | int)
                    )
                stack.extend((str(key), item))
        elif isinstance(node, list | tuple | set):
            stack.extend(node)
    ids.discard("")
    fields.discard("")
    if len(ids) > 1:
        raise AdviceReceiptRefused(UNVERIFIED, "ambiguous_receipt")
    if not ids and cited and isinstance(block, Mapping) and block.get("event_id"):
        # Only a stamp: decision-service still checks it matches nothing else (see below).
        ids.add(_canonical_id(block["event_id"]))
    return AdviceCitation(
        cited=cited, receipt_id=next(iter(ids), None), field_ids=frozenset(fields)
    )


def require_same_field(citation: AdviceCitation, field_id: str | None) -> None:
    """An advice-derived record names no field but the one its receipt is checked for."""
    if any(one != (field_id or None) for one in citation.field_ids):
        raise AdviceReceiptRefused(UNVERIFIED, "field_mismatch")


def require_validated(status: Any) -> None:
    """Advice the owner validated and did not verify (``blocked``) never enters a decision."""
    if status is not None and status != VALIDATED:
        raise AdviceReceiptRefused(UNVERIFIED, "advice_not_verified")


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
    beside: Mapping[str, Any] | None = None,
) -> AdviceCitation:
    """decision-service boundary: an advice-derived record must carry the owner's matching stamp.

    The owner lookup happened at the platform (the events owner); this checks the stamp reached
    the system of record for this receipt, tenant and field. Not advice-derived: unchanged.
    """
    citation = advice_citation(carrier, created_by=created_by, beside=beside)
    if not citation.cited:
        return citation
    receipt_id = require_receipt_id(citation)
    require_same_field(citation, field_id)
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
    require_validated(block.get("advisory_validation_status"))
    return citation
