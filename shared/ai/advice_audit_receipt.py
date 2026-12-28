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

A citation counts wherever it is written: any depth, any letter case, in any field of the body,
and also in body keys the model does not declare. A decision that declares no advice is not
affected, and advice the caller does not declare cannot be detected here. No function here
does I/O.

A write that has nowhere to keep a verified receipt refuses a body that cites advice
(``refuse_unbound_advice``): dropping the citation, or storing it unchecked, would hide it.

The scan runs on the event loop that also serves a valve CLOSE, so it visits each value once and
its size is bounded; a body over a bound is refused, never passed unchecked. Plain numbers and
the bytes of an embedded file cannot cite anything, so a large polygon or photo is not refused.
The wider bounds of the domain writes take up to 0.4 s, so there the scan lets the loop serve
other requests every few milliseconds (``_TURN``). A thread would not do: it holds the same GIL.
"""

from __future__ import annotations

import asyncio
import hashlib
import json
import os
import re
import unicodedata
from collections.abc import Generator, Mapping
from dataclasses import dataclass, replace
from datetime import UTC, datetime
from typing import Any, TypeVar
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
# What the advice was given about, as one digest: the field's boundary, crop, irrigation and active
# season when the advisor read them. The platform makes it, the advisor hands it back with the
# advice, and the advice event keeps it under this name.
FIELD_DIGEST_KEY = "field_material_digest"
# The field is no longer the one the advice was about, or is gone.
FIELD_CHANGED = "field_changed_since_advice"
# The advice was stored without that digest, so nobody can show that the field is the same.
FIELD_NOT_RECORDED = "field_state_not_recorded_with_advice"
_FIELD_REFUSALS_AR = {
    FIELD_CHANGED: "تغيّر الحقل بعد النصيحة التي بُني عليها القرار: حدوده أو محصوله أو ريّه أو موسمه. "
    "اطلب نصيحةً جديدة وسجّل قراراً جديداً.",
    FIELD_NOT_RECORDED: "صدرت النصيحة قبل أن يُحفَظ معها وصفُ الحقل، فلا يمكن إثبات أنّه لم يتغيّر بعدها. "
    "اطلب نصيحةً جديدة وسجّل قراراً جديداً.",
}
# decision-service cannot see the field. It asks the platform with this reason, and the platform
# asks again with the receipt it looked for under this name in the query.
FIELD_UNCHECKED = "advice_field_state_unchecked"
FIELD_UNCHANGED_KEY = "advice_field_unchanged"
# Whoever had to look could not. Always a 503, never "unchanged".
CHECK_UNAVAILABLE = "advice_field_check_unavailable"
UNAVAILABLE = "ADVICE_AUDIT_RECEIPT_UNAVAILABLE"

# What one body may make the scan read. Real decisions are far smaller.
MAX_DEPTH = 100
MAX_VALUES = 20_000
MAX_CHARS = 500_000
# Domain writes were never bounded, and a grid prescription has thousands of zones.
DOMAIN_MAX_VALUES = 200_000
DOMAIN_MAX_CHARS = 5_000_000
# Numbers, booleans and nulls: polygons and tracks. About 330,000 points.
MAX_PLAIN = 1_000_000
# How much one turn of the event loop reads: values, and characters at ``_CHARS_PER_VALUE`` each.
_TURN = 2048
_PAUSE_S = 0.001  # more than a bare turn: a dependency in a thread gets the GIL too
_CHARS_PER_VALUE = 128
_PIECE = 65_536
BODY_TOO_LARGE = "body_too_large_to_check"
# A part that what its batch had left did not hold. On its own it may still be small enough.
BATCH_TOO_LARGE = "batch_too_large_to_check"
UNBOUND_ADVICE = "advice_requires_governed_decision"

_HEX64 = re.compile(r"[a-f0-9]{64}\Z")
# Both read casefolded NFKC text. The reference is the marker, what separates it, and its token.
_EVIDENCE_REF = re.compile(r"ai[_\-\u2010-\u2015\u2212]advice\s*:([\W_]*)([^\s,;|\"'\[\](){}<>]*)")
_UUID_TEXT = re.compile(
    r"(?<![0-9a-f])[0-9a-f]{8}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{4}-?[0-9a-f]{12}(?![0-9a-f])"
)
_NOT_ALNUM = re.compile(r"[\W_]+")
_SPACE = re.compile(r"\s")
_DIGIT = re.compile(r"\d")
_FILE_HEAD = re.compile(r"data:[\w.+/=;-]{0,200};base64", re.ASCII | re.IGNORECASE)
_PLAIN = frozenset({int, float, bool, type(None)})
_END_OF_SENTENCE = ".!?:\u2026\u060c\u061b\u061f"


class AdviceReceiptRefused(Exception):
    """The record cites advice without a receipt the owner verified. Never a server error."""

    def __init__(self, code: str, reason: str, *, status_code: int = 422) -> None:
        super().__init__(f"{code}:{reason}")
        self.code = code
        self.reason = reason
        self.status_code = status_code

    def detail(self) -> dict[str, str]:
        words = _FIELD_REFUSALS_AR.get(self.reason)
        return {
            "code": self.code,
            "reason": self.reason,
            **({"message_ar": words} if words else {}),
        }


@dataclass(frozen=True)
class AdviceCitation:
    cited: bool
    receipt_id: str | None = None
    # Every field the record names, so a receipt cannot be checked for one and used for another.
    field_ids: frozenset[str] = frozenset()


class KeepsUndeclaredKeys(BaseModel):
    """A request model that remembers the body as it was sent.

    Pydantic silently drops the keys a model does not declare, so a citation written there would
    be lost and the record stored as if it cited nothing. The body is read only to look for a
    citation; the schema and the accepted bodies are unchanged.
    """

    _sent: dict[str, Any] = PrivateAttr(default_factory=dict)

    @model_validator(mode="wrap")
    @classmethod
    def _remember_sent(cls, data: Any, handler: Any) -> Any:
        model = handler(data)
        if isinstance(data, Mapping):
            model._sent = dict(data)
        return model

    @property
    def sent(self) -> dict[str, Any]:
        return self._sent

    @property
    def undeclared(self) -> dict[str, Any]:
        return {k: v for k, v in self._sent.items() if k not in type(self).model_fields}

    def beside(self, carrier: str | None = None) -> dict[str, Any]:
        """Everything in the body but ``carrier``, declared or not: what is searched beside it.

        ``model_copy`` can change a value after it was sent. The one that would be stored is
        searched as well as the one that was sent, the carrier's own dropped values included.
        """
        now = {**self.__dict__, **(self.__pydantic_extra__ or {})}
        body = {k: v for k, v in {**now, **self._sent}.items() if k != carrier}
        changed = {
            k: v for k, v in now.items() if k in self._sent and k != carrier and v != self._sent[k]
        }
        was, kept = (self._sent.get(carrier), now.get(carrier)) if carrier else (None, None)
        if was == kept:
            was = None
        elif isinstance(was, Mapping):
            kept = kept if isinstance(kept, Mapping) else {}
            was = {k: v for k, v in was.items() if k not in kept or kept[k] != v}
        return {"sent": body, "stored": changed, "dropped": was} if changed or was else body


class _TooDeep(AdviceReceiptRefused):
    """Too large in any batch: the depth of a body has nothing to do with what is beside it."""


def _too_large() -> AdviceReceiptRefused:
    return AdviceReceiptRefused(UNVERIFIED, BODY_TOO_LARGE)


@dataclass
class ScanRoom:
    """What a scan may still read. One scan has its own, or a batch shares one among its parts."""

    values: int = MAX_VALUES
    chars: int = MAX_CHARS
    plain: int = MAX_PLAIN
    # Read since the loop last had a turn, by any part: a batch of small parts pauses as well.
    work: int = 0
    untouched: bool = True  # no part of a batch has been read yet

    def spend_text(self, length: int) -> None:
        self.chars -= length
        self.work += length // _CHARS_PER_VALUE

    def half(self) -> ScanRoom:
        """What one part of a batch may use: a part that is too large leaves room for the rest."""
        return ScanRoom(self.values // 2, self.chars // 2, self.plain // 2, self.work)

    def take(self, part: ScanRoom, left: ScanRoom) -> None:
        """Take what was used of ``part``, of which ``left`` is left: below zero, all of it."""
        self.work, self.untouched = left.work, False
        self.values -= part.values - max(left.values, 0)
        self.chars -= part.chars - max(left.chars, 0)
        self.plain -= part.plain - max(left.plain, 0)


def domain_room() -> ScanRoom:
    """What one request to a domain write may make the scan read, however many parts it has."""
    return ScanRoom(DOMAIN_MAX_VALUES, DOMAIN_MAX_CHARS, MAX_PLAIN)


# A scan is a generator that yields after each turn of work and returns its result, so one body
# of code serves a caller that runs it through and one that lets the event loop run in between.
_T = TypeVar("_T")
_Turns = Generator[None, None, _T]


def _run_through(scan: _Turns[_T]) -> _T:
    while True:
        try:
            next(scan)
        except StopIteration as done:
            return done.value


async def _run_in_turns(scan: _Turns[_T]) -> _T:
    while True:
        try:
            next(scan)
        except StopIteration as done:
            return done.value
        await asyncio.sleep(_PAUSE_S)


def _fold(text: str, room: ScanRoom) -> _Turns[str]:
    """The text folded for comparison and taken from ``room``, or a refusal once it is too long.

    Folding is done in pieces: one character can become eighteen, and a long run of combining
    marks is sorted in more than linear time.
    """
    if len(text) > room.chars:
        raise _too_large()
    if text.isascii():
        room.spend_text(len(text))
        return text.casefold()
    pieces = []
    for start in range(0, len(text), 1024):
        pieces.append(unicodedata.normalize("NFKC", text[start : start + 1024]).casefold())
        room.spend_text(len(pieces[-1]))
        if room.chars < 0:
            raise _too_large()
        if len(pieces) % 8 == 0:
            yield
    return "".join(pieces)


def _token(folded: str) -> str:
    return _NOT_ALNUM.sub("", folded)


def _long_token(folded: str) -> _Turns[str]:
    pieces = []
    for start in range(0, len(folded), _PIECE):
        if start:
            yield
        pieces.append(_token(folded[start : start + _PIECE]))
    return "".join(pieces)


# What the key says about the value under it. A list passes its role on; an object does not.
# ``_REPLY_*`` names mean something only directly inside ``_REPLY``, a reply of the advisor.
_TEXT, _RECEIPT_ID, _STAMP, _PRODUCER, _FIELD, _REPLY, _REPLY_ID, _REPLY_EVENT = range(8)
_ROLES = {
    _token(RECEIPT_ID_KEY): _RECEIPT_ID,
    # The advisor's own replies: ``audit_event.receipt_id``, ``advice_receipt.receipt_id``.
    "auditeventreceiptid": _RECEIPT_ID,
    "auditevent": _REPLY,
    "advicereceipt": _REPLY,
    "receiptid": _REPLY_ID,
    "eventtype": _REPLY_EVENT,
    _token(RECEIPT_KEY): _STAMP,
    "producerid": _PRODUCER,
    "source": _PRODUCER,
    "advicereceiptids": _RECEIPT_ID,
    "createdby": _PRODUCER,
    "fieldid": _FIELD,
    "fieldids": _FIELD,
}


def _is_file(text: str) -> bool:
    """A base64 data URI. It holds one colon, so it cannot hold ``ai_advice:<id>``."""
    if text[:5].lower() != "data:" or not text.isascii() or text.find(":", 5) != -1:
        return False
    head, _, content = text.partition(",")
    return bool(content) and _FILE_HEAD.fullmatch(head) is not None


def _plain_values(value: Any) -> int:
    """How many plain values this is, alone or as a list of nothing else; 0 when it may cite."""
    if type(value) in _PLAIN:
        return 1
    if type(value) in (list, tuple) and _PLAIN.issuperset(map(type, value)):
        return len(value) + 1
    return 0


def _canonical_id(value: Any) -> str:
    """A UUID in its canonical form; anything else unchanged, for the caller to refuse."""
    text = str(value).strip()
    try:
        return str(UUID(text))
    except ValueError:
        return text


def _is_uuid(text: str) -> bool:
    if len(text) < 32:
        return False
    try:
        UUID(text)
    except ValueError:
        return False
    return True


def _is_word(token: str) -> bool:
    return len(token) <= 256 and all(ch.isalpha() or unicodedata.combining(ch) for ch in token)


def _referenced_ids(folded: str) -> _Turns[set[str]]:
    """The ids ``ai_advice:<id>`` references in this text name; ``""`` for one with no id.

    Prose is not a reference: "AI-advice: add 10mm", "ai_advice: none", "no_ai_advice:true".
    Whatever a consumer could read as one still is: a UUID anywhere in a text that has the
    marker, a long id after a space, and anything but a plain word attached to the marker.
    """
    ids: set[str] = set()
    prose = False
    for turn, match in enumerate(_EVIDENCE_REF.finditer(folded), 1):
        if turn % 1024 == 0:
            yield
        before = folded[match.start() - 1 : match.start()]
        if before.isascii() and before.isalnum():
            continue
        gap, token = match.group(1), match.group(2).rstrip(_END_OF_SENTENCE)
        if not token or _is_uuid(token) or "advice:" in token:
            ids.add(_canonical_id(token))
        elif _SPACE.search(gap):
            letters = yield from _long_token(token)
            if len(letters) >= 20 and _DIGIT.search(letters):
                ids.add(token)
            prose = True
        elif _is_word(token):
            prose = True
        else:
            ids.add(token)
        if len(ids) > 1:
            return ids  # refused as ambiguous, or without an id: nothing more to learn
    if prose:
        for start in range(0, len(folded), _PIECE):
            if start:
                yield
            # One that begins in this piece ends within the 37 characters after it.
            for match in _UUID_TEXT.finditer(folded, start, start + _PIECE + 37):
                if match.start() < start + _PIECE:
                    ids.add(_canonical_id(match.group()))
    return ids


def advice_citation(
    carrier: Mapping[str, Any] | None,
    *,
    created_by: str | None = None,
    provenance: Mapping[str, Any] | None = None,
    beside: Mapping[str, Any] | None = None,
) -> AdviceCitation:
    """Whether a decision value / dispatch command derives from advice, and the receipt it cites.

    Advice derivation is declared by any one of: an ``advice_receipt_id``, or the advisor's reply
    that holds it (``audit_event.receipt_id``); an ``advice_audit_receipt`` block; a
    ``producer_id`` or ``created_by`` naming the advisor; or an ``ai_advice:<receipt>`` evidence
    ref. Each counts at any depth of ``carrier``, ``provenance`` and ``beside`` (what the caller
    sent next to the carrier). Two different receipts in one record are refused: a decision cites
    the advice it was made from. So is a verification block anywhere but the carrier's top level,
    the one place the owner writes it.

    Each value is read once and only text is compared, so the work is linear in the body. A body
    over ``MAX_DEPTH``, ``MAX_VALUES``, ``MAX_CHARS`` or ``MAX_PLAIN`` is refused.
    """
    return _run_through(_scan(carrier, created_by, provenance, beside, ScanRoom()))


def _scan(
    carrier: Mapping[str, Any] | None,
    created_by: str | None,
    provenance: Mapping[str, Any] | None,
    beside: Mapping[str, Any] | None,
    room: ScanRoom,
) -> _Turns[AdviceCitation]:
    """``advice_citation`` within ``room``, which holds what is left of it when the scan ends."""
    value = carrier if isinstance(carrier, Mapping) else {}
    block = value.get(RECEIPT_KEY)
    cited = block is not None
    ids: set[str] = set()
    fields: set[str] = set()
    roles: dict[Any, int] = {}

    def read(text: str) -> _Turns[str]:
        """The text folded for comparison, after its references are taken."""
        nonlocal cited
        folded = yield from _fold(text, room)
        if "advice" in folded and (found := (yield from _referenced_ids(folded))):
            cited = True
            name(*found)
        return folded

    def name(*found: str) -> None:
        ids.update(one for one in found if one)
        if len(ids) > 1:
            raise AdviceReceiptRefused(UNVERIFIED, "ambiguous_receipt")

    def spend(plain: int) -> None:
        """Count one value: ``plain`` numbers, or with 0 one that has to be looked at."""
        room.work += 1 + plain // _CHARS_PER_VALUE
        if plain:
            room.plain -= plain
        else:
            room.values -= 1
        if room.values < 0 or room.plain < 0:
            raise _too_large()

    stack: list[tuple[Any, int, int]] = [
        (
            {k: v for k, v in value.items() if k != RECEIPT_KEY}
            if value is carrier
            else carrier,  # a list, a text or a model: it has no place for a stamp, only citations
            _TEXT,
            1,
        ),
        ({"created_by": created_by, "provenance": provenance}, _TEXT, 0),
        (beside, _TEXT, 1),
    ]
    while stack:
        if room.work >= _TURN:
            room.work = 0
            yield
        node, role, depth = stack.pop()
        room.work += 1
        if isinstance(node, BaseModel):
            node = {**node.__dict__, **(node.__pydantic_extra__ or {})}
        if isinstance(node, Mapping | list | tuple | set):
            if depth > MAX_DEPTH:
                raise _TooDeep(UNVERIFIED, BODY_TOO_LARGE)
            if not isinstance(node, Mapping):
                for one in node:
                    # A number names a receipt or a field only under a key that says so.
                    plain = 0 if role in (_RECEIPT_ID, _FIELD) else _plain_values(one)
                    spend(plain)
                    if not plain:
                        stack.append((one, role, depth + 1))
                    if room.work >= _TURN:
                        room.work = 0
                        yield
                continue
            if role == _RECEIPT_ID:
                raise AdviceReceiptRefused(UNVERIFIED, "malformed_receipt_id")
            for key, item in node.items():
                if room.work >= _TURN:
                    room.work = 0
                    yield
                if key not in roles:
                    folded = yield from read(str(key))
                    roles[key] = _ROLES.get((yield from _long_token(folded)), _TEXT)
                item_role = roles[key]
                plain = 1 if item is None else _plain_values(item) if item_role == _TEXT else 0
                spend(plain)
                if plain:
                    continue
                if item_role == _STAMP:
                    raise AdviceReceiptRefused(UNVERIFIED, "unknown_receipt_position")
                if item_role == _REPLY_ID and role == _REPLY:
                    item_role = _RECEIPT_ID
                if item_role == _RECEIPT_ID or (
                    item_role == _REPLY_EVENT and role == _REPLY and item == EVENT_TYPE
                ):
                    cited = True
                stack.append((item, item_role, depth + 1))
        elif isinstance(node, str):
            if role not in (_RECEIPT_ID, _FIELD) and _is_file(node):
                continue
            folded = yield from read(node)
            if role == _RECEIPT_ID:
                name(_canonical_id(node))
            elif role == _FIELD:
                fields.add(node.strip())
            elif role == _PRODUCER:
                cited = cited or (yield from _long_token(folded)) in ADVISOR_PRODUCERS
        elif role == _RECEIPT_ID and node is not None:
            name(_canonical_id(node))
        elif role == _FIELD and isinstance(node, int):
            fields.add(str(node))
    fields.discard("")
    if not ids and isinstance(block, Mapping) and block.get("event_id"):
        # Only a stamp: decision-service still checks it matches nothing else (see below).
        event_id = block["event_id"]
        ids.add(_canonical_id(event_id) if isinstance(event_id, str) else "malformed")
    return AdviceCitation(
        cited=cited, receipt_id=next(iter(ids), None), field_ids=frozenset(fields)
    )


async def refuse_unbound_advice(
    body: KeepsUndeclaredKeys | Mapping[str, Any],
    *,
    producer: str | None = None,
    room: ScanRoom | None = None,
) -> None:
    """Refuse a body that cites advice, for a write that has nowhere to keep a verified receipt.

    ``producer`` is who the row will say made it, when that is not in the body. ``room`` is what
    is left for this body of a batch that shares one; ``BATCH_TOO_LARGE`` is the reason when it is
    not known that this body is too large on its own. A body that cites nothing passes. Actions
    that stop, close, cancel or reject must not call this.
    """
    sent = body.beside() if isinstance(body, KeepsUndeclaredKeys) else body
    whole = room if room is not None else domain_room()
    part = whole.half() if room is not None else whole
    before = replace(part)
    try:
        cited = (await _run_in_turns(_scan(None, producer, None, sent, part))).cited
    except AdviceReceiptRefused as exc:
        if exc.reason == BODY_TOO_LARGE:
            if whole.untouched or isinstance(exc, _TooDeep):
                raise
            raise AdviceReceiptRefused(UNVERIFIED, BATCH_TOO_LARGE) from exc
        cited = True  # two receipts, a malformed one or a stamp: a citation all the same
    finally:
        if part is not whole:
            whole.take(before, part)
    if cited:
        raise AdviceReceiptRefused(REQUIRED, UNBOUND_ADVICE)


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


# Rollout is explicit: only the owner holds the Ed25519 seed; consumers receive a pinned
# public key. An already configured key makes that boundary strict even without the flag.
_SIGNATURE = "owner_signature"
_SIGNATURE_PREFIX = b"sahool.advice_audit_receipt.ed25519.v1\x00"
_STAMP_FIELDS = frozenset(
    {
        "schema",
        "verified_by",
        "event_type",
        "event_id",
        "tenant_id",
        "field_id",
        "payload_hash",
        "occurred_at",
        "advisory_validation_status",
    }
)
# Signed into the stamp when the record leaves for decision-service (``seal_body``).
BODY_DIGEST = "body_sha256"
# A bounded canonical string (like the remaining signed fields). Present only after
# the owner enables age checks and the field's farm has a managed age policy.
FARM_AGE_KEY = "farm_age_policy"
ADVICE_MAX_AGE_HOURS = {
    "irrigation": 24,
    "fertigation": 24,
    "soil": 48,
    "pesticides": 48,
    "other": 72,
}
# The database that dates the advice and the service that reads the date keep separate clocks.
CLOCK_SKEW_S = 60
_HEX128 = re.compile(r"[a-f0-9]{128}\Z")


def _signature_unavailable() -> AdviceReceiptRefused:
    return AdviceReceiptRefused(
        UNAVAILABLE, "receipt_signature_configuration_unavailable", status_code=503
    )


def _signature_required() -> bool:
    value = os.getenv("ADVICE_RECEIPT_SIGNATURE_REQUIRED", "").strip().lower()
    if value not in {"", "0", "false", "no", "off", "1", "true", "yes", "on"}:
        raise _signature_unavailable()
    # An age limit on a date nobody signed would limit nothing.
    return value in {"1", "true", "yes", "on"} or bool(os.getenv("ADVICE_RECEIPT_MAX_AGE_SECONDS"))


def _key_bytes(name: str) -> bytes | None:
    raw = os.getenv(name, "")
    if not raw:
        return None
    if not _HEX64.fullmatch(raw):
        raise _signature_unavailable()
    return bytes.fromhex(raw)


def _signature_message(block: Mapping[str, Any]) -> bytes:
    # The stamp is not included in the citation walk. Bound every signed field here before
    # encoding it, so a forged deeply nested extra field cannot exhaust the verifier.
    if len(block) > len(_STAMP_FIELDS) + 3 or (
        set(block) - {_SIGNATURE, BODY_DIGEST, FARM_AGE_KEY} != _STAMP_FIELDS
    ):
        raise AdviceReceiptRefused(UNVERIFIED, "receipt_signature_invalid")
    value = {key: item for key, item in block.items() if key != _SIGNATURE}
    for key, item in value.items():
        if item is None and key in {"field_id", "advisory_validation_status"}:
            continue
        if not isinstance(item, str) or len(item) > 4096:
            raise AdviceReceiptRefused(UNVERIFIED, "receipt_signature_invalid")
    try:
        return _SIGNATURE_PREFIX + json.dumps(
            value, sort_keys=True, separators=(",", ":"), ensure_ascii=True
        ).encode("ascii")
    except (ValueError, TypeError) as exc:
        raise AdviceReceiptRefused(UNVERIFIED, "receipt_signature_invalid") from exc


def sign_configured_stamp(block: dict[str, Any]) -> dict[str, Any]:
    """Owner-only signing after a successful persisted-receipt lookup."""
    required = _signature_required()
    seed = _key_bytes("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY")
    if seed is None:
        if (
            required
            or os.getenv("ADVICE_RECEIPT_VERIFY_PUBLIC_KEY")
            or os.getenv("ADVICE_RECEIPT_VERIFY_PREVIOUS_PUBLIC_KEY")
        ):
            raise _signature_unavailable()
        return block  # legacy wire contract until explicit rollout; not signed evidence
    message = _signature_message(block)
    try:
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

        private = Ed25519PrivateKey.from_private_bytes(seed)
        pinned = _key_bytes("ADVICE_RECEIPT_VERIFY_PUBLIC_KEY")
        # While keys change the platform still signs with the one before, until the last reader
        # has the new one.
        previous = _key_bytes("ADVICE_RECEIPT_VERIFY_PREVIOUS_PUBLIC_KEY")
        own = private.public_key().public_bytes_raw()
        if (pinned or previous) and (pinned is None or own not in (pinned, previous)):
            raise _signature_unavailable()
        signature = private.sign(message).hex()
    except (ValueError, ImportError) as exc:
        raise _signature_unavailable() from exc
    return {**block, _SIGNATURE: signature}


def signed_stamp(*, farm_age_policy: str | None = None, **fields: Any) -> dict[str, Any]:
    """``stamp`` with the owner's signature, where signing is configured."""
    block = stamp(**fields)
    if farm_age_policy is not None:
        block[FARM_AGE_KEY] = farm_age_policy
    _check_age(block, None)  # what cites it is not known here: check_advice_age asks again
    return sign_configured_stamp(block)


def advice_fingerprint(req: Any, *, actor_id: str, validation=None, field_digest=None) -> str:
    """What makes two advice events the same advice: caller, question, evidence, output, the
    answer shown, what the owner's validation said (a later verdict is a new event), and the state
    of the field (the same question asked again after a change is new advice)."""
    from shared.ai.structured_advisory import digest

    return digest(
        {
            "tenant_id": req.tenant_id,
            "actor_id": actor_id,
            "field_id": req.field_id,
            FIELD_DIGEST_KEY: field_digest,
            "endpoint_mode": req.endpoint_mode,
            "question": req.question,
            "evidence_ids": list(req.evidence_ids),
            "confidence": req.confidence,
            "selected_imagery_date": req.selected_imagery_date,
            "model_output": None if req.model_output is None else digest(req.model_output),
            "answer_digest": req.answer_digest,
            "validation": [(validation or {}).get("status"), (validation or {}).get("reason")],
            "soil_sampling_plans": digest(req.soil_sampling_plans)
            if req.soil_sampling_plans
            else None,
        }
    )


def _body_digest(body: Mapping[str, Any], carrier_key: str) -> str:
    """The body as the wire carries it, the stamp itself left out."""
    rest = {**body, carrier_key: {k: v for k, v in body[carrier_key].items() if k != RECEIPT_KEY}}
    wire = json.loads(json.dumps(rest))  # keys become text before they are sorted
    return hashlib.sha256(json.dumps([carrier_key, wire], sort_keys=True).encode()).hexdigest()


def seal_body(body: dict[str, Any], carrier_key: str) -> dict[str, Any]:
    """Owner only: sign, into the stamp, the one body it leaves the platform with.

    The signature of a stamp alone says that the advice exists, not what cites it: whoever may
    write to decision-service could move the stamp of one decision to another on the same field.
    Call it on the final body, with a stamp the owner has just made. Unsigned stamps stay so.
    """
    carrier = body.get(carrier_key)
    block = carrier.get(RECEIPT_KEY) if isinstance(carrier, Mapping) else None
    if not isinstance(block, Mapping) or _SIGNATURE not in block:
        return body
    sealed = {k: v for k, v in block.items() if k != _SIGNATURE}
    sealed[BODY_DIGEST] = _body_digest(body, carrier_key)
    return {**body, carrier_key: {**carrier, RECEIPT_KEY: sign_configured_stamp(sealed)}}


def _is_as_it_arrived(payload: KeepsUndeclaredKeys, carrier_key: str) -> bool:
    """Is the record about to be stored the one that was sent? decision-service takes one step of
    its own: it moves a typed provenance into the decision value."""
    sent = type(payload).model_validate(payload.sent).model_dump(mode="json")
    expected = [sent]
    if provenance := sent.get("provenance"):
        moved = {**sent[carrier_key], "decision_provenance": provenance}
        expected.append({**sent, carrier_key: moved, "provenance": None})
    stored = json.dumps(payload.model_dump(mode="json"), sort_keys=True)
    return any(stored == json.dumps(body, sort_keys=True) for body in expected)


def check_decision_receipt(payload: Any, carrier_key: str, *, tenant_id: str) -> AdviceCitation:
    """``check_stamped_receipt`` for a record that has just arrived, and the seal on its body."""
    if isinstance(payload, KeepsUndeclaredKeys):
        beside, sent = payload.beside(carrier_key), payload.sent
    else:  # a direct caller may pass a plain attribute record
        sent = {**vars(payload), **(getattr(payload, "__pydantic_extra__", None) or {})}
        beside = {key: value for key, value in sent.items() if key != carrier_key}
    carrier = getattr(payload, carrier_key)
    citation = check_stamped_receipt(
        carrier, tenant_id=tenant_id, field_id=payload.field_id, beside=beside
    )
    if citation.cited and os.getenv("ADVICE_RECEIPT_VERIFY_PUBLIC_KEY"):
        try:
            same = carrier[RECEIPT_KEY].get(BODY_DIGEST) == _body_digest(sent, carrier_key)
            if same and isinstance(payload, KeepsUndeclaredKeys):
                same = _is_as_it_arrived(payload, carrier_key)
        except (AttributeError, KeyError, TypeError, ValueError, RecursionError):
            same = False  # what arrived is not a body the platform can have sealed
        if not same:
            raise AdviceReceiptRefused(UNVERIFIED, "receipt_sealed_for_another_body")
    return citation


_ANY_KIND = "other"
# Water and fertilizer at once. Its specialty, which says who approves it, is and stays ``soil``.
_FERTIGATION = "fertigation"


def _age_limits() -> dict[str, int]:
    """The owner's limits in seconds by kind of operation: one number for all, or a list such as
    ``irrigation=86400,soil=172800,other=604800``. The kinds are the specialties of ADR-0052, and
    ``fertigation``: a word for how long advice lasts, not for who may approve."""
    from shared.security.specialty_authority import SPECIALTIES

    raw = os.getenv("ADVICE_RECEIPT_MAX_AGE_SECONDS", "")
    if not raw:
        return {}
    limits: dict[str, int] = {}
    for part in raw.split(",") if "=" in raw else [f"{_ANY_KIND}={raw}"]:
        kind, _, seconds = part.partition("=")
        if (
            kind in limits
            or kind not in SPECIALTIES | {_ANY_KIND, _FERTIGATION}
            or not re.fullmatch(r"[1-9][0-9]{0,8}", seconds)
        ):
            raise AdviceReceiptRefused(
                UNAVAILABLE, "receipt_age_configuration_unavailable", status_code=503
            )
        limits[kind] = int(seconds)
    return limits


def _age_limit(limits: Mapping[str, int], *sources: Any) -> int:
    """The limit for what ``sources`` say is being done; the shortest one where that is not clear.

    A record may name its operation in more than one place, and the shortest of them holds.
    Fertigation is an irrigation and work on the soil: its own limit can only shorten those two.
    """
    from shared.security.specialty_authority import GENERIC_DECISION_TYPES, resolve_operation

    shortest = min(limits.values())
    general = limits.get(_ANY_KIND, shortest)
    found, generic = set(), False
    todo = [s for s in sources if isinstance(s, Mapping)]
    for source in todo:
        # ``beside`` arrives wrapped: KeepsUndeclaredKeys.beside, bind_advice_payload.
        todo += [source[k] for k in ("sent", "stored", "beside") if isinstance(source.get(k), dict)]
        for key in ("decision_type", "action_type", "operation_type", "category"):
            named = source.get(key)
            if named is None or named == "":
                continue
            kind = str(named).strip().lower()
            known, specialty = resolve_operation(kind)
            if kind in GENERIC_DECISION_TYPES:
                generic = True
            elif kind.startswith(_FERTIGATION):
                own = {_FERTIGATION} & limits.keys()
                found |= {limits.get(k, general) for k in {"irrigation", "soil"} | own}
            elif known:
                found.add(limits.get(specialty or _ANY_KIND, general))
            elif key != "category":  # a category is a free label; the others name an operation
                return shortest
    return min(found) if found else general if generic else shortest


def _bounded_age_limits(block: Mapping[str, Any] | None = None) -> dict[str, int]:
    """Apply ADR-0055 to *any* owner profile, including old overlarge settings."""
    from shared.security.specialty_authority import SPECIALTIES

    limits = _age_limits()
    if not limits:
        return {}

    # Cap even a global setting, a missing specialty and a too-large legacy limit.
    # An omitted fertigation key adds NO shorter general limit to a named operation.
    fallback = limits.get(_ANY_KIND, min(limits.values()))
    bounded = {
        kind: min(
            limits.get(kind, fallback),
            ADVICE_MAX_AGE_HOURS.get(kind, ADVICE_MAX_AGE_HOURS[_ANY_KIND]) * 3600,
        )
        for kind in SPECIALTIES | {_ANY_KIND}
    }
    bounded[_FERTIGATION] = min(
        limits.get(_FERTIGATION, ADVICE_MAX_AGE_HOURS[_FERTIGATION] * 3600),
        bounded["irrigation"],
        bounded["soil"],
    )
    if block is not None and FARM_AGE_KEY in block:
        # Only the owner's signed stamp, never an age or farm supplied alongside it.
        try:
            snapshot = json.loads(block[FARM_AGE_KEY])
            applied = snapshot["effective_seconds"]
            if set(applied) != bounded.keys() or not all(
                type(n) is int and n > 0 for n in applied.values()
            ):
                raise ValueError
            # A service with a tighter environment still applies its own limit.
            bounded = {kind: min(n, applied[kind]) for kind, n in bounded.items()}
        except (KeyError, TypeError, ValueError, AttributeError, RecursionError) as exc:
            raise AdviceReceiptRefused(UNVERIFIED, "receipt_age_policy_invalid") from exc
    return bounded


def farm_age_snapshot(row: Mapping[str, Any]) -> str | None:
    """Freeze the applied policy beside its farm, configured values and revision (ADR-0055)."""
    limits = _bounded_age_limits()
    if not limits or row["version"] == 0:
        return None
    hours = row["value"]
    for kind, n in hours.items():
        if type(n) is not int or not 1 <= n <= ADVICE_MAX_AGE_HOURS.get(kind, 0):
            raise AdviceReceiptRefused(
                UNAVAILABLE, "receipt_age_configuration_unavailable", status_code=503
            )
        limits[kind] = min(limits[kind], n * 3600)
    # The farm has a single general selector for operations with no dedicated
    # control. Keep any more restrictive service-specific ceiling.
    if _ANY_KIND in hours:
        for kind in limits.keys() - ADVICE_MAX_AGE_HOURS.keys():
            limits[kind] = min(limits[kind], hours[_ANY_KIND] * 3600)
    limits[_FERTIGATION] = min(limits[_FERTIGATION], limits["irrigation"], limits["soil"])
    return json.dumps(
        {
            "farm_id": row["farm_id"],
            "version": row["version"],
            "value": hours,
            "effective_seconds": limits,
        },
        sort_keys=True,
        separators=(",", ":"),
    )


def farm_age_revision(snapshot: str | None) -> str | None:
    """Compare what the owner used with its current policy without echoing settings in a 409."""
    return hashlib.sha256(snapshot.encode()).hexdigest() if snapshot is not None else None


def check_advice_age(block: Mapping[str, Any], *sources: Any) -> None:
    """Refuse advice older than the owner's limit for the operation that ``sources`` name."""
    limits = _bounded_age_limits(block)
    if limits:
        _check_age(block, _age_limit(limits, *sources))


def _check_age(block: Mapping[str, Any], limit: int | None) -> None:
    """No limit unless the owner set one. ``None``: older than every one of them."""
    if limit is None:
        limits = _bounded_age_limits(block)
        if not limits:
            return
        limit = max(limits.values())
    try:
        occurred = datetime.fromisoformat(block["occurred_at"])
        age = (datetime.now(UTC) - occurred).total_seconds()  # a date without a zone raises
    except (KeyError, TypeError, ValueError, OverflowError) as exc:
        raise AdviceReceiptRefused(UNVERIFIED, "receipt_time_invalid") from exc
    if age < -CLOCK_SKEW_S:
        raise AdviceReceiptRefused(UNVERIFIED, "receipt_time_in_the_future")
    if age > limit:
        raise AdviceReceiptRefused(UNVERIFIED, "receipt_expired")


def _check_configured_signature(block: Mapping[str, Any]) -> None:
    required = _signature_required()
    public = _key_bytes("ADVICE_RECEIPT_VERIFY_PUBLIC_KEY")
    previous = _key_bytes("ADVICE_RECEIPT_VERIFY_PREVIOUS_PUBLIC_KEY")
    if public is None:
        if (
            required
            or previous
            or _SIGNATURE in block
            or os.getenv("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY")
        ):
            raise _signature_unavailable()
        return  # legacy compatibility is not cryptographic verification
    signature = block.get(_SIGNATURE)
    if not isinstance(signature, str) or not _HEX128.fullmatch(signature):
        raise AdviceReceiptRefused(UNVERIFIED, "receipt_signature_missing_or_invalid")
    message = _signature_message(block)
    try:
        from cryptography.exceptions import InvalidSignature
        from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PublicKey
    except ImportError as exc:
        raise _signature_unavailable() from exc
    # The key before this one still verifies what it signed while the change of keys lasts.
    for key in filter(None, (public, previous)):
        try:
            Ed25519PublicKey.from_public_bytes(key).verify(bytes.fromhex(signature), message)
            return
        except (InvalidSignature, ValueError):
            continue
    raise AdviceReceiptRefused(UNVERIFIED, "receipt_signature_invalid")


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
    block = carrier.get(RECEIPT_KEY) if isinstance(carrier, Mapping) else None
    if not isinstance(block, Mapping):
        raise AdviceReceiptRefused(REQUIRED, "owner_verification_missing")
    if (
        block.get("schema") != SCHEMA
        or block.get("verified_by") != VERIFIER
        or block.get("event_type") != EVENT_TYPE
        or not all(isinstance(block.get(k), str) for k in ("event_id", "tenant_id", "payload_hash"))
        or not _HEX64.match(block["payload_hash"])
    ):
        raise AdviceReceiptRefused(UNVERIFIED, "not_owner_verified")
    if block["event_id"] != receipt_id:
        raise AdviceReceiptRefused(UNVERIFIED, "receipt_mismatch")
    if canonical_tenant(block["tenant_id"]) != canonical_tenant(tenant_id):
        raise AdviceReceiptRefused(UNVERIFIED, "tenant_mismatch")
    if (block.get("field_id") or None) != (field_id or None):
        raise AdviceReceiptRefused(UNVERIFIED, "field_mismatch")
    require_validated(block.get("advisory_validation_status"))
    _check_configured_signature(block)
    check_advice_age(block, carrier, beside)
    return citation
