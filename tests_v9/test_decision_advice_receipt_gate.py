"""ADR-0055 Decision Integrity: advice enters a governed decision only with a verified receipt.

Unit level. What the database holds, refuses or cannot answer is measured with real connections
in ``test_decision_advice_receipt_live_pg.py``, not here:

* a citation is found however it is spelled, and a decision that declares none is untouched;
* the platform's decision client refuses a citation it cannot resolve before decision-service is
  called;
* an approval is held until its advice has a receipt, and the owner is asked again to decide it;
* an unkeyed advisor request reads the owner's read-only projection, may write audit records,
  and cannot create a pending approval;
* general chat still answers when the advice event cannot be persisted.
"""

from __future__ import annotations

import asyncio
import importlib
import json
import os
from datetime import UTC, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace

import httpx
import pytest
from fastapi import HTTPException
from pydantic import BaseModel
from starlette.requests import Request

from services.ai_agronomist import advisor_request, agent_stores, main, tool_loop
from services.ai_agronomist import ai_evidence_runtime as runtime
from services.ai_agronomist.advisor_request import AdvisorQuery
from services.ai_agronomist.agent_stores import ApprovalWriteUnconfirmedError
from services.ai_agronomist.approval_receipts import HeldApprovals, verify_approval_receipt
from shared.ai import advice_audit_receipt as contract

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
TENANT = "00000000-0000-0000-0000-00000000a055"
FIELD = "field-a055"
RECEIPT = "6f1f8f0e-5d0a-4c55-9d55-0000000a0055"


def _stamp(**overrides):
    return {
        **contract.stamp(
            event_id=RECEIPT,
            tenant_id=TENANT,
            field_id=FIELD,
            payload_hash="b" * 64,
            occurred_at="2026-12-23T10:00:00+00:00",
            advisory_validation_status=None,
        ),
        **overrides,
    }


# ── shared contract ─────────────────────────────────────────────────────────────────────────


@pytest.mark.parametrize(
    ("value", "created_by", "cited", "receipt"),
    [
        ({"mm": 1}, None, False, None),
        ({"mm": 1}, "user-1", False, None),
        ({"advice_receipt_id": RECEIPT}, None, True, RECEIPT),
        ({"decision_provenance": {"producer_id": "ai_agronomist"}}, None, True, None),
        ({"decision_provenance": {"evidence_refs": [f"ai_advice:{RECEIPT}"]}}, None, True, RECEIPT),
        ({}, "service:ai_agronomist", True, None),
        ({"advice_audit_receipt": _stamp()}, None, True, RECEIPT),
        ({"advice_receipt_id": RECEIPT.upper()}, None, True, RECEIPT),
        ({"advice_receipt_id": None}, None, False, None),
        ({"advice_receipt_id": ""}, None, True, None),
        ({"plan": [{"AdviceReceiptID": RECEIPT}]}, None, True, RECEIPT),
        ({"note": f"from \uff41\uff49_advice:{RECEIPT}, then edited"}, None, True, RECEIPT),
        ({}, "Sahool AI-Agronomist", True, None),
        ({"advice": "keep the ai_advice wording"}, None, False, None),
        ({"producer_id": "ai_agronomist_reviewer"}, None, False, None),
        ({"producer_id": ["user-1", ["AI-Agronomist"]]}, None, True, None),
        # The advisor's own replies, copied as they came.
        ({"audit_event": {"status": "recorded", "receipt_id": RECEIPT}}, None, True, RECEIPT),
        ({"audit_event.receipt_id": RECEIPT}, None, True, RECEIPT),
        ({"advice_receipt": {"receipt_id": RECEIPT, "field_id": FIELD}}, None, True, RECEIPT),
        (
            {"audit_event": {"event_type": contract.EVENT_TYPE, "receipt_id": None}},
            None,
            True,
            None,
        ),
        # The same names elsewhere mean something else.
        ({"receipt_id": "lab-7"}, None, False, None),
        ({"purchase": {"receipt_id": RECEIPT}}, None, False, None),
        ({"audit_event": {"event_type": "field.updated"}}, None, False, None),
    ],
)
def test_advice_citation_is_declared_not_guessed(value, created_by, cited, receipt):
    citation = contract.advice_citation(value, created_by=created_by)
    assert (citation.cited, citation.receipt_id) == (cited, receipt)


@pytest.mark.parametrize(
    "text",
    [
        "AI-advice: add 10mm next week",
        "ai_advice: none",
        "ai_advice: none.",
        "no_ai_advice:true",
        "AI-advice: 10 mm, then wait",
        "AI-advice: بدون",
        "ai_advice:لا",
        "AI-advice: 2026-12-23T10:00:00Z was dry",
        "field 7f1f8f0e-5d0a-4c55-9d55-0000000a0055 had no advice: skip",
    ],
)
def test_prose_about_advice_is_not_a_reference(text):
    assert contract.advice_citation({"note": text, text: 1}) == contract.AdviceCitation(False)


@pytest.mark.parametrize(
    ("text", "receipt"),
    [
        (f"ai_advice:{RECEIPT}", RECEIPT),
        (f"AI-Advice: {RECEIPT.upper()}.", RECEIPT),
        (f"no_ai_advice:{RECEIPT}", RECEIPT),
        (f"ai_advice:{RECEIPT.replace('-', '')}", RECEIPT),
        (f"ai_advice:{{{RECEIPT}}}", RECEIPT),
        (f"ai_advice:urn:uuid:{RECEIPT}", RECEIPT),
        (f'ai_advice = "ai_advice:" , "{RECEIPT}"', RECEIPT),
        (f"AI-advice: see event {RECEIPT} from Monday", RECEIPT),
        (f"ai_advice:none, ai_advice:{RECEIPT}", RECEIPT),
        # What UUID() reads beyond ASCII hexadecimal.
        ("ai_advice: " + RECEIPT.translate(str.maketrans("0", "\u0660")), RECEIPT),
        # No consumer can resolve these; they are still references, and refused as such.
        ("ai_advice:rec-123", "rec-123"),
        ("ai_advice: 6f1f8f0e-5d0a-4c55-9d55", "6f1f8f0e-5d0a-4c55-9d55"),
        ("ai_advice: none/ai_advice:rec-1", "none/ai_advice:rec-1"),
        ("ai_advice:", None),
    ],
)
def test_everything_a_consumer_could_read_as_a_reference_is_one(text, receipt):
    for carrier in ({"note": text}, {"refs": [{"deep": text}]}, {text: 1}):
        assert contract.advice_citation(carrier) == contract.AdviceCitation(True, receipt)
    assert contract.advice_citation({}, beside={"region": text}).cited


class _ReadOnce(dict):
    """An object that counts how often it is read, and may never be turned into text."""

    reads = 0

    def items(self):
        type(self).reads += 1
        return super().items()

    def __str__(self):
        raise AssertionError("a whole object was turned into text")

    __repr__ = __str__


@pytest.mark.parametrize("key", ["created_by", "producer_id", "field_id", "note"])
def test_the_scan_reads_each_value_once(monkeypatch, key):
    """The cost is counted, not timed: a nested key once turned its whole subtree into text."""
    folded = []
    fold = contract._fold
    monkeypatch.setattr(
        contract, "_fold", lambda text, room: folded.append(text) or fold(text, room)
    )
    levels, pad = contract.MAX_DEPTH - 2, "x" * 100_000
    value = {"pad": pad}
    for _ in range(levels):
        value = _ReadOnce({key: [value]} if levels < 60 else {key: value})
    _ReadOnce.reads = 0
    assert contract.advice_citation({"plan": value}).cited is False
    assert _ReadOnce.reads == levels
    assert folded.count(pad) == 1
    assert sum(map(len, folded)) < len(pad) + 100, "keys are folded once, not once per level"


@pytest.mark.parametrize("key", ["advice_receipt_id", "advice_audit_receipt"])
def test_an_object_in_place_of_an_id_is_refused_unread(key):
    value = _ReadOnce({"x": 1})
    for _ in range(100_000):
        value = _ReadOnce({"x": value})
    block = {"advice_audit_receipt": {**_stamp(), "event_id": value}}
    carriers = [{"plan": {key: value}}, block]
    for carrier in carriers:
        with pytest.raises(contract.AdviceReceiptRefused) as refused:
            contract.check_stamped_receipt(carrier, tenant_id=TENANT, field_id=FIELD)
        assert refused.value.code == contract.UNVERIFIED
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        contract.advice_citation({"advice_receipt_id": [{"id": RECEIPT}]})
    assert refused.value.reason == "malformed_receipt_id"
    receipt = {"advice_receipt_id": RECEIPT}
    for part in ("event_id", "tenant_id", "payload_hash"):
        with pytest.raises(contract.AdviceReceiptRefused) as refused:
            contract.check_stamped_receipt(
                {**receipt, "advice_audit_receipt": {**_stamp(), part: value}},
                tenant_id=TENANT,
                field_id=FIELD,
            )
        assert refused.value.reason == "not_owner_verified"


def _nested(levels, wrap):
    value = 1
    for _ in range(levels):
        value = wrap(value)
    return value


@pytest.mark.parametrize(
    ("within", "over"),
    [
        (
            _nested(contract.MAX_DEPTH - 1, lambda v: {"p": v}),
            _nested(contract.MAX_DEPTH, lambda v: {"p": v}),
        ),
        (None, _nested(100_000, lambda v: [v])),
        ([""] * (contract.MAX_VALUES - 3), [""] * contract.MAX_VALUES),
        # Numbers cite nothing and have their own, larger bound, alone or as points.
        ([0] * (contract.MAX_PLAIN - 100), [0] * (contract.MAX_PLAIN + 1)),
        (
            [[44.1, 15.2]] * (contract.MAX_PLAIN // 3 - 100),
            [[44.1, 15.2]] * (contract.MAX_PLAIN // 3 + 1),
        ),
        ([{"n": None}] * (contract.MAX_VALUES - 3), [{"n": None}] * contract.MAX_VALUES),
        ("x" * (contract.MAX_CHARS - 100), "x" * contract.MAX_CHARS),
        (None, ["x" * 1000] * (contract.MAX_CHARS // 1000)),
        # One character that folds to eighteen is counted as it is read, not as it is sent.
        (None, "\ufdfa" * (contract.MAX_CHARS // 10)),
    ],
    ids=[
        "depth",
        "no-recursion",
        "values",
        "numbers",
        "points",
        "objects",
        "one-text",
        "all-texts",
        "folded-text",
    ],
)
def test_a_body_over_a_bound_is_refused_not_passed(within, over):
    assert contract.advice_citation({"v": within}).cited is False
    # The citation sits beside it: an unfinished search is never reported as "no advice".
    for carrier, beside in (({"v": over}, None), ({}, {"v": over}), ({"v": over}, {"c": FIELD})):
        with pytest.raises(contract.AdviceReceiptRefused) as refused:
            contract.check_stamped_receipt(carrier, tenant_id=TENANT, field_id=FIELD, beside=beside)
        assert refused.value.detail() == {
            "code": contract.UNVERIFIED,
            "reason": "body_too_large_to_check",
        }


@pytest.mark.parametrize(
    "value",
    [
        {"advice_receipt_id": 5},
        {"advice_receipt_ids": [5, 6]},
        {"advice_receipt_ids": [[5, 6]]},
        {"audit_event": {"receipt_id": [7]}},
    ],
    ids=["number", "list", "nested-list", "advisor-reply"],
)
def test_a_number_under_a_receipt_key_is_still_a_citation(value):
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        _refuse_unbound({"plan": value})
    assert refused.value.reason == "advice_requires_governed_decision"


def test_a_number_under_a_field_key_is_still_a_named_field():
    assert contract.advice_citation({"field_ids": [7, 8]}).field_ids == {"7", "8"}
    assert contract.advice_citation({"field_id": 7}).field_ids == {"7"}


def _refuse_unbound(body, **beside) -> None:
    asyncio.run(contract.refuse_unbound_advice(body, **beside))


_PHOTO = "data:image/jpeg;base64," + "Zm9v" * contract.MAX_CHARS


@pytest.mark.parametrize(
    ("text", "cited"),
    [
        (_PHOTO, False),
        (_PHOTO.replace("data:", "DATA:", 1), False),
        ("data:,ai_advice:" + RECEIPT, True),
        (f"data:text/plain;base64,Zm9v ai_advice:{RECEIPT}", True),
        ("ai_advice:" + RECEIPT + " " + _PHOTO[:100], True),
    ],
    ids=["photo", "upper-case", "no-base64", "text-after-the-file", "text-before-the-file"],
)
def test_the_bytes_of_an_embedded_photo_are_not_read_as_text(text, cited):
    assert contract.advice_citation({"photo_uri": text}).cited is cited


def test_long_text_that_only_claims_to_be_a_file_is_still_bounded():
    for text in ("data:" + _PHOTO[5:].replace(";base64", ""), _PHOTO + "\u0661", _PHOTO + ":"):
        with pytest.raises(contract.AdviceReceiptRefused) as refused:
            contract.advice_citation({"photo_uri": text})
        assert refused.value.reason == contract.BODY_TOO_LARGE
    # Under a receipt key it is an id like any other, and a malformed one.
    assert contract.advice_citation({"advice_receipt_id": _PHOTO[:100]}).cited is True


@pytest.mark.parametrize(
    "body",
    [
        {"advice_receipt_id": RECEIPT},
        {"advice_receipt_id": ""},
        {"advice_receipt_id": {"id": RECEIPT}},
        {"advice_audit_receipt": _stamp()},
        {"refs": [f"ai_advice:{RECEIPT}", "ai_advice:7f1f8f0e-5d0a-4c55-9d55-0000000a0055"]},
        {"created_by": "service:ai_agronomist"},
    ],
    ids=["id", "empty-id", "malformed-id", "stamp", "two-receipts", "producer"],
)
def test_a_write_that_keeps_no_receipt_refuses_every_citation_with_one_reason(body):
    """Even one the governed routes would refuse for another reason, and even a verified one."""

    class Body(contract.KeepsUndeclaredKeys):
        note: str = ""

    for sent in (body, Body.model_validate(body), {"details": [body]}):
        with pytest.raises(contract.AdviceReceiptRefused) as refused:
            _refuse_unbound(sent)
        assert refused.value.status_code == 422
        assert refused.value.detail() == {
            "code": contract.REQUIRED,
            "reason": "advice_requires_governed_decision",
        }


def test_a_write_that_keeps_no_receipt_accepts_a_body_that_cites_nothing():
    _refuse_unbound({"note": "نصيحة الجار: زد الري", "source": "manual"})
    _refuse_unbound({}, producer="weather-engine")
    with pytest.raises(contract.AdviceReceiptRefused):
        _refuse_unbound({}, producer="ai-agronomist")


# A body at the bound, and how often its scan lets the loop go: about once in 2,048 values or in
# a quarter of a million characters.
_WHOLE = {
    "values": (lambda: ["abc"] * 199_000, 175),
    "keys": (lambda: {f"k{n}": "abc" for n in range(199_000)}, 175),
    "numbers": (lambda: [[1, 2]] * 330_000, 145),
    "texts": (lambda: ["x" * 1_000] * 4_900, 18),
    "references": (lambda: "ai_advice: none " * 300_000, 330),
    "folded": (lambda: "\ufdfa" * 270_000, 30),
    "one-token": (lambda: "ai_advice: " + "a" * 4_900_000, 135),
    "ids": (lambda: "ai_advice: none " + "abcdef01-" * 540_000, 68),
    "one-key": (lambda: {"a-" * 2_400_000: 1}, 66),
}


@pytest.fixture
def pauses(monkeypatch):
    """How long each pause of the check was."""
    taken = []

    async def pause(seconds):
        taken.append(seconds)
        await asyncio.sleep(0)

    monkeypatch.setattr(contract, "asyncio", SimpleNamespace(sleep=pause))
    return taken


@pytest.mark.parametrize("shape", _WHOLE)
def test_a_body_at_the_bound_does_not_hold_the_loop_a_valve_close_waits_for(pauses, shape):
    """Counted, not timed. The measured latency of a close is in ADR-0055."""
    body, least = _WHOLE[shape]
    _refuse_unbound({"v": body()})
    assert len(pauses) >= least


@pytest.mark.parametrize(
    ("part", "count", "least"),
    [
        (["abc"] * 1_000, 190, 90),  # values: each part alone is under one turn
        ("x" * 20_000, 190, 14),  # text: a value or two in each part
        ([1] * 5_000, 190, 3),  # numbers
        ("", 5_000, 7),  # nothing to read, and still a scan each
    ],
    ids=["values", "text", "numbers", "empty"],
)
def test_small_parts_of_a_batch_pause_as_one_large_body_does(pauses, part, count, least):
    room = contract.domain_room()
    for _ in range(count):
        _refuse_unbound({"v": part}, room=room)
    assert len(pauses) >= least


def test_another_request_is_served_while_a_large_body_is_read():
    async def both():
        order = []

        async def close():
            order.append("closed")

        large = asyncio.create_task(contract.refuse_unbound_advice({"v": ["abc"] * 100_000}))
        large.add_done_callback(lambda _: order.append("read"))
        await asyncio.sleep(0)
        await asyncio.gather(large, close())
        return order

    assert asyncio.run(both()) == ["closed", "read"]


@pytest.mark.parametrize("at", [-40, -36, -20, -1, 0, 5])
def test_an_id_across_two_pieces_of_a_long_text_is_found_whole(at):
    marker = "ai_advice: none "
    pad = "-" * (contract._PIECE + at - len(marker) - 1) + " "
    found = contract.advice_citation({"note": marker + pad + RECEIPT})
    assert found.receipt_id == RECEIPT
    # Forty hex digits are not an id, though the first piece ends after thirty-two of them.
    assert not contract.advice_citation({"note": marker + pad + "a" * 40}).cited


def test_a_batch_shares_one_bound_and_one_part_leaves_room_for_the_rest():
    room = contract.ScanRoom(values=1_000, chars=10_000, plain=100)
    for large in ({"v": ["a"] * 600}, {"v": "x" * 6_000}, {"v": [[1] * 60]}):
        with pytest.raises(contract.AdviceReceiptRefused) as refused:
            asyncio.run(contract.refuse_unbound_advice(large, room=room))
        # The first had a whole share, so it is too large itself; the rest might fit elsewhere.
        first = large == {"v": ["a"] * 600}
        assert refused.value.reason == (
            contract.BODY_TOO_LARGE if first else contract.BATCH_TOO_LARGE
        )
    # Half of the values were spent on the first; a text over the bound is not read.
    assert 480 <= room.values <= 500 and room.chars > 9_000
    _refuse_unbound({"v": ["a"] * 200}, room=room)
    with pytest.raises(contract.AdviceReceiptRefused):
        _refuse_unbound({"v": ["a"] * 200}, room=room)
    assert room.values >= 0


def test_the_text_of_each_part_is_taken_from_what_the_batch_shares():
    room = contract.ScanRoom(values=1_000, chars=10_000, plain=100)
    for left in (7_000, 4_000):
        _refuse_unbound({"v": "x" * 3_000}, room=room)
        assert left - 50 <= room.chars <= left  # and the names of the keys
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        _refuse_unbound({"v": "x" * 3_000}, room=room)
    assert refused.value.reason == contract.BATCH_TOO_LARGE


def test_a_text_that_grows_past_the_bound_is_paid_for_as_far_as_it_was_read():
    room = contract.ScanRoom(values=1_000, chars=1_000_000, plain=100)
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        _refuse_unbound({"v": "\ufdfa" * 30_000}, room=room)  # each folds to eighteen
    assert refused.value.reason == contract.BODY_TOO_LARGE
    assert 400_000 <= room.chars <= 500_000


def test_a_part_nested_too_deeply_is_too_large_in_any_batch():
    room = contract.domain_room()
    _refuse_unbound({"note": "مشاهدة"}, room=room)
    deep: list = []
    for _ in range(contract.MAX_DEPTH + 1):
        deep = [deep]
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        _refuse_unbound({"v": deep}, room=room)
    assert refused.value.reason == contract.BODY_TOO_LARGE


def test_a_part_far_over_the_bound_does_not_overdraw_what_the_rest_share():
    room = contract.ScanRoom(values=1_000, chars=10_000, plain=100)
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        _refuse_unbound({"v": [1] * 5_000}, room=room)
    assert refused.value.reason == contract.BODY_TOO_LARGE
    _refuse_unbound({"note": "مشاهدة", "count": 3}, room=room)


def test_a_domain_write_has_a_larger_bound_and_it_is_a_bound():
    _refuse_unbound({"v": [""] * (contract.DOMAIN_MAX_VALUES - 3)})
    _refuse_unbound({"v": "x" * (contract.DOMAIN_MAX_CHARS - 100)})
    for over in ([""] * contract.DOMAIN_MAX_VALUES, "x" * contract.DOMAIN_MAX_CHARS):
        with pytest.raises(contract.AdviceReceiptRefused) as refused:
            _refuse_unbound({"v": over})
        assert refused.value.reason == contract.BODY_TOO_LARGE


def test_two_different_receipts_are_refused():
    value = {
        "advice_receipt_id": RECEIPT,
        "decision_provenance": {
            "evidence_refs": ["ai_advice:7f1f8f0e-5d0a-4c55-9d55-0000000a0055"]
        },
    }
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        contract.advice_citation(value)
    assert refused.value.detail() == {"code": contract.UNVERIFIED, "reason": "ambiguous_receipt"}


def test_one_receipt_in_two_letter_cases_is_one_receipt():
    value = {"advice_receipt_id": RECEIPT.upper(), "evidence_refs": [f"ai_advice:{RECEIPT}"]}
    assert contract.advice_citation(value).receipt_id == RECEIPT


def test_a_stamp_anywhere_but_the_owners_place_is_refused():
    for carrier, beside in (({"plan": {contract.RECEIPT_KEY: _stamp()}}, None), ({}, {"x": 1})):
        beside = beside and {contract.RECEIPT_KEY: _stamp()}
        with pytest.raises(contract.AdviceReceiptRefused) as refused:
            contract.advice_citation(carrier, beside=beside)
        assert refused.value.reason == "unknown_receipt_position"


@pytest.mark.parametrize(
    ("change", "reason"),
    [
        ({}, None),
        ({"advisory_validation_status": "verified"}, None),
        ({"advisory_validation_status": "blocked"}, "advice_not_verified"),
        ({"payload_hash": "b" * 63}, "not_owner_verified"),
        ({"payload_hash": None}, "not_owner_verified"),
        ({"schema": "x"}, "not_owner_verified"),
        ({"event_type": "field.updated"}, "not_owner_verified"),
    ],
)
def test_the_stamp_is_checked_whole(change, reason):
    carrier = {"advice_receipt_id": RECEIPT, contract.RECEIPT_KEY: _stamp(**change)}
    if reason is None:
        contract.check_stamped_receipt(carrier, tenant_id=TENANT, field_id=FIELD)
        return
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        contract.check_stamped_receipt(carrier, tenant_id=TENANT, field_id=FIELD)
    assert refused.value.reason == reason


def test_undeclared_body_keys_are_kept_without_changing_the_model():
    class Body(contract.KeepsUndeclaredKeys):
        mm: int = 0

    body = Body.model_validate({"mm": 1, "advice_receipt_id": RECEIPT})
    assert body.undeclared == {"advice_receipt_id": RECEIPT}
    assert body.model_dump() == {"mm": 1}
    assert set(Body.model_json_schema()["properties"]) == {"mm"}
    assert body.model_copy(update={"mm": 2}).undeclared == body.undeclared
    assert body.beside() == {"mm": 1, "advice_receipt_id": RECEIPT}
    assert body.beside("mm") == {"advice_receipt_id": RECEIPT}
    # Defaults are part of the validated body, and a model built in Python has one too.
    assert Body().beside() == Body.model_construct().beside() == {"mm": 0}


def test_keys_a_nested_model_drops_are_searched_too():
    class Row(BaseModel):
        mm: int = 0

    class Body(contract.KeepsUndeclaredKeys):
        rows: list[Row] = []

    body = Body.model_validate({"rows": [{"mm": 1, "advice_receipt_id": RECEIPT}]})
    assert contract.advice_citation({}, beside=body.beside()).receipt_id == RECEIPT
    built = Body(rows=[Row(mm=1)])
    assert contract.advice_citation({}, beside=built.beside()).cited is False


def test_stamp_is_deterministic_so_a_retried_decision_keeps_its_digest():
    assert _stamp() == _stamp()
    assert set(_stamp()) == {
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


# ── platform decision client: refusals that need no owner lookup ────────────────────────────


@pytest.fixture
def platform(monkeypatch):
    monkeypatch.syspath_prepend(str(ROOT / "services/sahool-platform"))
    importlib.import_module("api.main")
    internal = importlib.import_module("api.routers.internal_service")
    client = importlib.import_module("api.decision_service_client")
    posted, looked_up = [], []

    async def post(path, payload, **kwargs):
        posted.append((path, payload, kwargs))
        return {"accepted": True}

    async def resolve(**scope):
        looked_up.append(scope)
        return _stamp()

    monkeypatch.setattr(client, "decision_post_json", post)
    monkeypatch.setattr(internal, "resolve_advice_receipt", resolve)
    return internal, client, posted, looked_up


async def test_platform_forwards_non_advice_decisions_without_an_owner_lookup(platform):
    _, client, posted, looked_up = platform
    payload = {"field_id": FIELD, "decision_value": {"mm": 4}, "created_by": "user-1"}
    await client.record_decision(payload, tenant_id=TENANT)
    assert posted == [("/v1/decisions/record", payload, {"tenant_id": TENANT})]
    assert looked_up == []


async def test_platform_refuses_advice_without_a_receipt_and_without_a_lookup(platform):
    _, client, posted, looked_up = platform
    payload = {
        "field_id": FIELD,
        "decision_value": {"mm": 1},
        "provenance": {"producer_id": "ai_agronomist", "model_or_rule_version": "1"},
    }
    with pytest.raises(HTTPException) as refused:
        await client.record_decision(payload, tenant_id=TENANT)
    assert refused.value.detail == {"code": contract.REQUIRED, "reason": "receipt_id_missing"}
    assert posted == [] and looked_up == []


@pytest.mark.parametrize("tenant", [None, ""])
async def test_a_citation_without_a_tenant_is_not_forwarded(platform, tenant):
    _, client, posted, looked_up = platform
    payload = {"field_id": FIELD, "decision_value": {"advice_receipt_id": RECEIPT}}
    with pytest.raises(HTTPException) as refused:
        await client.record_decision(payload, tenant_id=tenant)
    assert refused.value.detail == {"code": contract.UNVERIFIED, "reason": "tenant_missing"}
    assert posted == [] and looked_up == []
    await client.record_decision({"decision_value": {"mm": 1}}, tenant_id=tenant)
    assert len(posted) == 1


async def test_platform_gates_dispatch_commands_that_cite_advice(platform):
    _, client, posted, looked_up = platform
    body = {"recommendation_id": "r", "action_type": "irrigation", "field_id": FIELD}
    await client.record_dispatch_decision(
        {**body, "command": {"advice_receipt_id": RECEIPT}}, tenant_id=TENANT
    )
    await client.record_dispatch_decision({**body, "command": None}, tenant_id=TENANT)
    assert posted[0][1]["command"]["advice_audit_receipt"] == _stamp()
    assert posted[1][1]["command"] is None
    assert looked_up == [{"tenant_id": TENANT, "field_id": FIELD, "receipt_id": RECEIPT}]


@pytest.mark.parametrize("key", ["region", "crop_id", "season_id", "decision_type"])
async def test_the_client_searches_the_whole_payload(platform, key):
    _, client, posted, looked_up = platform
    payload = {"field_id": FIELD, "decision_value": {"mm": 1}, key: f"ai_advice:{RECEIPT}"}
    await client.record_decision(payload, tenant_id=TENANT)
    assert looked_up == [{"tenant_id": TENANT, "field_id": FIELD, "receipt_id": RECEIPT}]
    assert posted[0][1]["decision_value"]["advice_audit_receipt"] == _stamp()


async def test_a_payload_its_route_checked_is_not_checked_twice(platform):
    _, client, posted, looked_up = platform
    payload = {"field_id": FIELD, "decision_value": {"advice_receipt_id": RECEIPT}}
    await client.record_decision(client.AdviceChecked(payload), tenant_id=TENANT)
    assert posted[0][1] == payload and looked_up == []
    # Only that object is exempt: a changed copy is an ordinary payload again.
    await client.record_decision({**client.AdviceChecked(payload), "x": 1}, tenant_id=TENANT)
    assert len(looked_up) == 1


# ── advisor: unkeyed requests ───────────────────────────────────────────────────────────────


async def test_unkeyed_request_runs_behind_a_gate_that_refuses_pending_approvals():
    gates = []

    async def run(gate):
        gates.append(gate)
        return {"status": "ok"}

    await advisor_request.run_advisor_request(
        AdvisorQuery(question="q"),
        endpoint_mode="chat",
        x_tenant_id=TENANT,
        x_agent_token=None,
        gateway_user_id=None,
        actor_headers={},
        replay_keys=None,
        store=None,
        run_advisor=run,
    )
    (gate,) = gates
    assert gate is not None
    gate()  # The advice event may be sent: the owner deduplicates it.
    saved = []
    gate.save(saved.append, {"tool": "read", "outcome": "called"})
    with pytest.raises(advisor_request.AdvisorApprovalRequiresIdempotencyKey):
        gate.save(saved.append, {"id": "a1", "tool_call_id": "c1", "status": "pending"})
    assert saved == [{"tool": "read", "outcome": "called"}]


_FIELD_STATE = {
    "projection_mode": "read_only",
    "canonical_field_state": {"schema_version": "canonical_field_state.v1", "field_id": FIELD},
    "ai_context_pack": {
        "field_id": FIELD,
        "tenant_id": TENANT,
        "ai_policy_envelope": {
            "contract": "sahool.ai_policy_envelope",
            "contract_version": 2,
            "version": "v52",
            "tenant_id": TENANT,
            "policy_mode": "local_only",
            "allowed_tools": [],
            "external_llm_allowed": False,
            "external_tts_allowed": False,
            "ai_generation_allowed": False,
        },
    },
}


@pytest.fixture
def owner_http(monkeypatch):
    real_client = httpx.AsyncClient
    monkeypatch.setattr(runtime, "AGENT_TOKEN", "receipt-gate-token")
    monkeypatch.setenv("PLATFORM_TENANT_ASSERTION_KEY", "k" * 32)
    monkeypatch.setenv("SAHOOL_ADVISOR_ENGINE_PROPOSALS", "0")
    monkeypatch.setattr(main, "_ADVISOR_REQUEST_STORE", None)

    def install(handler):
        transport = httpx.MockTransport(handler)
        monkeypatch.setattr(
            httpx, "AsyncClient", lambda **kw: real_client(transport=transport, **kw)
        )

    return install


def _unkeyed_chat():
    return main._build_evidence_response(
        AdvisorQuery(question="ما قياسات الحقل؟", field_id=FIELD),
        endpoint_mode="chat",
        x_tenant_id=TENANT,
        replay_keys=None,
    )


async def test_unkeyed_request_asks_the_owner_for_the_read_only_projection(owner_http):
    seen = []

    async def handler(request):
        if request.url.path == f"/internal/fields/{FIELD}/state":
            seen.append(dict(request.url.params))
            return httpx.Response(200, json=_FIELD_STATE)
        if request.url.path == "/internal/events/ai-advice":
            return httpx.Response(200, json={"persisted": True, "receipt_id": RECEIPT})
        return httpx.Response(200, json={"annotations": [], "edges": []})

    owner_http(handler)
    result = await asyncio.wait_for(_unkeyed_chat(), timeout=10)
    assert seen and seen[0]["projection_read_only"] == "true"
    assert result["audit_event"]["status"] == "recorded"
    assert result["audit_event"]["receipt_id"] == RECEIPT


@pytest.mark.parametrize(
    ("code", "body", "status"),
    [(503, {}, "failed"), (200, {"persisted": False}, "not_persisted"), (502, {}, "unconfirmed")],
)
async def test_general_chat_answers_when_the_audit_event_is_not_persisted(
    owner_http, code, body, status
):
    async def handler(request):
        if request.url.path == f"/internal/fields/{FIELD}/state":
            return httpx.Response(200, json=_FIELD_STATE)
        if request.url.path == "/internal/events/ai-advice":
            return httpx.Response(code, json=body)
        return httpx.Response(200, json={"annotations": [], "edges": []})

    owner_http(handler)
    result = await asyncio.wait_for(_unkeyed_chat(), timeout=10)
    assert result["status"] == "ok" and result["answer_ar"]
    assert result["audit_event"]["status"] == status
    assert "receipt_id" not in result["audit_event"] or not result["audit_event"]["receipt_id"]


# ── advisor: approvals wait for the receipt ─────────────────────────────────────────────────


class _Loop:
    """One held approval, as the tool loop produces it, and what reached the stores."""

    def __init__(self, *, field=FIELD, fail=None):
        self.stored, self.audited, self.fail = [], [], fail
        self.held = HeldApprovals(save_audit=self.audited.append, save_approval=self._save)
        out = tool_loop.run_tool_calls(
            [{"tool": "schedule_irrigation", "params": {"field_id": field, "plan": "12 mm"}}],
            allowed_capabilities=["can_send_recommendations"],
            fetcher=None,
            tenant_id=TENANT,
            actor="ai_agronomist",
            timestamp="2026-12-23T10:00:00Z",
            audit_saver=self.held.audit,
            approval_saver=self.held.approval,
        )
        self.calls, self.pending = out["tool_calls"], out["pending_approvals"]
        assert self.stored == self.audited == [], "nothing is stored before the receipt"

    def _save(self, request):
        if self.fail:
            raise self.fail
        self.stored.append(request)

    def settle(self, event):
        return self.held.settle(self.calls, self.pending, event, field_id=FIELD)


_RECORDED = {"status": "recorded", "persisted": True, "receipt_id": RECEIPT}


def test_an_approval_is_stored_with_the_receipt_then_audited():
    loop = _Loop()
    calls, pending, notice = loop.settle(_RECORDED)
    assert notice == {} and calls == loop.calls
    assert pending == loop.stored
    assert loop.stored[0]["advice_receipt"] == {"receipt_id": RECEIPT, "field_id": FIELD}
    assert [r["outcome"] for r in loop.audited] == ["pending_approval"]


@pytest.mark.parametrize(
    ("event", "options", "reason", "retryable"),
    [
        ({"status": "failed", "http_status": 503}, {}, "advice_receipt_not_persisted", True),
        ({"status": "skipped"}, {}, "advice_receipt_not_persisted", True),
        ({"status": "not_persisted"}, {}, "advice_receipt_not_persisted", True),
        # Only a recorded event is a receipt, even when an id comes with another status.
        ({**_RECORDED, "status": "not_persisted"}, {}, "advice_receipt_not_persisted", True),
        ({"status": "unconfirmed"}, {}, "advice_receipt_unconfirmed", True),
        # An owner that predates receipt ids cannot verify one later.
        ({"status": "recorded", "persisted": True}, {}, "advice_receipt_not_persisted", True),
        (
            {**_RECORDED, "advisory_validation": {"status": "blocked"}},
            {},
            "advice_not_verified",
            False,
        ),
        (_RECORDED, {"field": "another-field"}, "advice_receipt_field_mismatch", False),
        (_RECORDED, {"fail": RuntimeError("down")}, "approval_not_persisted", True),
        (
            _RECORDED,
            {"fail": ApprovalWriteUnconfirmedError("lost")},
            "approval_write_unconfirmed",
            True,
        ),
    ],
)
def test_without_a_usable_receipt_no_approval_is_stored(event, options, reason, retryable):
    loop = _Loop(**options)
    calls, pending, notice = loop.settle(event)
    assert pending == loop.stored == []
    assert (calls[0]["outcome"], calls[0]["reason"]) == ("failed", reason)
    assert "approval_id" not in calls[0]
    assert notice["approvals_withheld"]["reason"] == reason
    assert notice["approvals_withheld"]["retryable"] is retryable
    (audit,) = loop.audited
    assert (audit["outcome"], audit["result_summary"]) == ("failed", reason)


@pytest.mark.parametrize("requested_by", ["model", "client"])
@pytest.mark.parametrize("persisted", [True, False])
async def test_an_approval_from_either_tool_loop_waits_for_the_receipt(
    monkeypatch, owner_http, requested_by, persisted
):
    """The whole advisor request: the model's own tool loop runs apart from the client's."""
    from services.ai_agronomist import ai_generation

    monkeypatch.setenv("AI_GENERATION_ENABLED", "1")
    monkeypatch.setenv("AI_PROVIDER", "openrouter")
    monkeypatch.setenv("AI_MODEL", "deepseek/deepseek-chat")
    monkeypatch.setenv("OPENROUTER_API_KEY", "test-key")
    policy = {
        "ai_generation_allowed": True,
        "data_sharing_level": "full_external",
        "allowed_capabilities": ["can_read_field_data", "can_send_recommendations"],
    }
    monkeypatch.setattr(runtime.TENANT_POLICY, "get_policy", lambda _tenant: policy)
    pack = _FIELD_STATE["ai_context_pack"]
    envelope = {
        **pack["ai_policy_envelope"],
        "policy_mode": "full_external",
        "external_llm_allowed": True,
        "ai_generation_allowed": True,
        "allowed_tools": ["schedule_irrigation"],
    }
    state = {**_FIELD_STATE, "ai_context_pack": {**pack, "ai_policy_envelope": envelope}}
    params = {"field_id": FIELD, "plan": "12 mm"}
    stored, audited, stored_before_the_event, model_calls = [], [], [], []

    async def handler(request):
        path = request.url.path
        if path == f"/internal/fields/{FIELD}/state":
            return httpx.Response(200, json=state)
        if path == "/internal/events/ai-advice":
            stored_before_the_event.append(len(stored))
            code = 200 if persisted else 503
            return httpx.Response(code, json={"persisted": True, "receipt_id": RECEIPT})
        if path.endswith("/chat/completions"):
            model_calls.append(path)
            message, finish = {"content": "waiting for a person"}, "stop"
            if len(model_calls) == 1 and requested_by == "model":
                function = {"name": "schedule_irrigation", "arguments": json.dumps(params)}
                call = {"id": "tc-1", "type": "function", "function": function}
                message, finish = {"content": None, "tool_calls": [call]}, "tool_calls"
            choice = {"message": message, "finish_reason": finish}
            return httpx.Response(200, json={"choices": [choice]})
        return httpx.Response(200, json={"annotations": [], "edges": []})

    owner_http(handler)
    monkeypatch.setattr(ai_generation.httpx, "AsyncClient", httpx.AsyncClient)
    sent = [{"tool": "schedule_irrigation", "params": params}] if requested_by == "client" else []
    answer = await asyncio.wait_for(
        runtime.build_evidence_response(
            AdvisorQuery(question="schedule it", field_id=FIELD, tool_calls=sent),
            endpoint_mode="chat",
            x_tenant_id=TENANT,
            save_agent_tool_audit=audited.append,
            save_pending_approval=stored.append,
            before_owner_write=lambda: None,
        ),
        timeout=20,
    )
    assert model_calls, "the model was asked"
    assert answer["provider_tool_rounds"] == (1 if requested_by == "model" else 0)
    assert stored_before_the_event == [0], "nothing is stored before the owner answers"
    (call,) = answer["tool_calls"]
    if persisted:
        (approval,) = stored
        assert approval["advice_receipt"] == {"receipt_id": RECEIPT, "field_id": FIELD}
        assert answer["pending_approvals"] == stored and "approvals_withheld" not in answer
        assert [r["outcome"] for r in audited] == [call["outcome"]] == ["pending_approval"]
    else:
        assert stored == answer["pending_approvals"] == []
        assert answer["approvals_withheld"]["reason"] == "advice_receipt_not_persisted"
        assert [r["outcome"] for r in audited] == [call["outcome"]] == ["failed"]


def test_no_transition_adds_removes_or_swaps_the_receipt():
    receipt = {"receipt_id": RECEIPT, "field_id": FIELD}
    base = {
        "id": "a1",
        "status": "pending",
        "tenant_id": TENANT,
        "tool": "schedule_irrigation",
        "input_hash": "h",
        "params": {"field_id": FIELD},
        "requested_by": "farmer-1",
    }
    decided = {"status": "approved", "approver": "agro-7"}
    for stored, sent, accepted in (
        (receipt, receipt, True),
        (None, receipt, False),
        (receipt, None, False),
        (receipt, {**receipt, "field_id": "other"}, False),
    ):
        store = agent_stores.InMemoryApprovalStore()
        store.create({**base, **({"advice_receipt": stored} if stored else {})})
        record = {**base, **decided, **({"advice_receipt": sent} if sent else {})}
        assert (
            bool(
                store.transition(
                    "a1", tenant_id=TENANT, expected_status="pending", new_record=record
                )
            )
            is accepted
        )
        assert store.get("a1")["status"] == ("approved" if accepted else "pending")


@pytest.mark.parametrize(
    ("code", "body", "status", "detail"),
    [
        # An owner that predates the lookup: a 200 without a stamp is not a verification.
        (200, {"engine_proposals": {"proposals": []}}, 503, contract.UNAVAILABLE),
        (200, {"advice_audit_receipt": _stamp(field_id="other")}, 409, contract.UNVERIFIED),
        (200, {"advice_audit_receipt": _stamp(tenant_id=RECEIPT)}, 409, contract.UNVERIFIED),
        (500, {}, 503, contract.UNAVAILABLE),
        (403, {"detail": "x"}, 403, None),
    ],
)
async def test_the_owners_reply_is_checked_not_trusted(owner_http, code, body, status, detail):
    seen = []

    async def handler(request):
        seen.append(request)
        return httpx.Response(code, json=body)

    owner_http(handler)
    record = {
        "actor": "ai_agronomist",
        "advice_receipt": {"receipt_id": RECEIPT, "field_id": FIELD},
    }
    scope = {"type": "http", "method": "POST", "headers": [(b"authorization", b"Bearer t")]}
    with pytest.raises(HTTPException) as refused:
        await verify_approval_receipt(record, Request(scope), tenant=TENANT, user_id="agro-7")
    assert refused.value.status_code == status
    if detail:
        assert refused.value.detail["code"] == detail
    (request,) = seen
    assert request.url.params["advice_receipt_id"] == RECEIPT
    assert request.headers["authorization"] == "Bearer t"
    assert request.headers["x-user-id"] == "agro-7"


# ── owner route: one event per advice ───────────────────────────────────────────────────────


def test_advice_fingerprint_separates_what_makes_another_advice(platform):
    internal, _, _, _ = platform
    req = internal.api_models.InternalAIAdviceEventRequest(
        tenant_id=TENANT, field_id=FIELD, question="q", evidence_ids=["kg:1"], confidence=0.4
    )
    same = internal.advice_fingerprint(req, actor_id="u1")
    assert same == internal.advice_fingerprint(req.model_copy(), actor_id="u1")
    others = [
        internal.advice_fingerprint(req, actor_id="u2"),
        internal.advice_fingerprint(req, actor_id="u1", field_digest="d" * 64),
        *(
            internal.advice_fingerprint(req.model_copy(update=change), actor_id="u1")
            for change in (
                {"model_output": "{}"},
                {"model_output": "{ }"},
                {"soil_sampling_plans": [{"plan_id": "p1"}]},
                {"soil_sampling_plans": [{"plan_id": "p2"}]},
                {"evidence_ids": ["kg:2"]},
                {"confidence": 0.5},
                {"confidence": None},
                {"answer_digest": "a" * 64},
            )
        ),
        *(
            internal.advice_fingerprint(req, actor_id="u1", validation=outcome)
            for outcome in (
                {"status": "verified"},
                {"status": "blocked", "reason": "a"},
                {"status": "blocked", "reason": "b"},
            )
        ),
    ]
    assert len({same, *others}) == len(others) + 1


@pytest.fixture
def receipt_signature_keys(monkeypatch):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    owner = Ed25519PrivateKey.generate()
    monkeypatch.setenv("ADVICE_RECEIPT_SIGNATURE_REQUIRED", "1")
    monkeypatch.setenv("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY", owner.private_bytes_raw().hex())
    monkeypatch.setenv(
        "ADVICE_RECEIPT_VERIFY_PUBLIC_KEY", owner.public_key().public_bytes_raw().hex()
    )
    return owner


def _check_signed(block):
    return contract.check_stamped_receipt(
        {contract.RECEIPT_ID_KEY: RECEIPT, contract.RECEIPT_KEY: block},
        tenant_id=TENANT,
        field_id=FIELD,
    )


def test_signed_receipt_deterministic_and_consumer_needs_no_private_key(
    monkeypatch, receipt_signature_keys
):
    signed = contract.sign_configured_stamp(_stamp())
    assert signed == contract.sign_configured_stamp(_stamp())
    monkeypatch.delenv("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY")
    assert _check_signed(signed).receipt_id == RECEIPT
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        contract.sign_configured_stamp(_stamp())
    assert refused.value.status_code == 503


@pytest.mark.parametrize(
    "change",
    [
        {"payload_hash": "a" * 64},
        {"occurred_at": "2026-12-24T10:00:00+00:00"},
        {"advisory_validation_status": "verified"},
        {"field_id": "another-field"},
        {"tenant_id": "00000000-0000-0000-0000-00000000b055"},
        {"owner_signature": "0" * 128},
        {"owner_signature": None},
        {"unsigned_extension": {"unexpected": True}},
    ],
    ids=["hash", "time", "validation", "field", "tenant", "signature", "null", "extension"],
)
def test_signed_receipt_tampering_is_refused(receipt_signature_keys, change):
    signed = contract.sign_configured_stamp(_stamp())
    with pytest.raises(contract.AdviceReceiptRefused):
        _check_signed({**signed, **change})


def test_configured_public_key_cannot_be_bypassed_by_switch_or_unsigned_stamp(
    monkeypatch, receipt_signature_keys
):
    monkeypatch.setenv("ADVICE_RECEIPT_SIGNATURE_REQUIRED", "0")
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        _check_signed(_stamp())
    assert refused.value.reason == "receipt_signature_missing_or_invalid"


def test_wrong_or_missing_verifier_key_is_refused(monkeypatch, receipt_signature_keys):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    signed = contract.sign_configured_stamp(_stamp())
    other = Ed25519PrivateKey.generate()
    monkeypatch.setenv(
        "ADVICE_RECEIPT_VERIFY_PUBLIC_KEY", other.public_key().public_bytes_raw().hex()
    )
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        _check_signed(signed)
    assert refused.value.reason == "receipt_signature_invalid"
    monkeypatch.delenv("ADVICE_RECEIPT_VERIFY_PUBLIC_KEY")
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        _check_signed(signed)
    assert refused.value.status_code == 503
    monkeypatch.setenv("ADVICE_RECEIPT_SIGNATURE_REQUIRED", "0")
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        _check_signed(signed)
    assert refused.value.status_code == 503


@pytest.mark.parametrize(
    "name", ["ADVICE_RECEIPT_SIGNING_PRIVATE_KEY", "ADVICE_RECEIPT_VERIFY_PUBLIC_KEY"]
)
def test_malformed_key_fails_closed(monkeypatch, receipt_signature_keys, name):
    monkeypatch.setenv(name, "misconfigured")
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        if name.endswith("PRIVATE_KEY"):
            contract.sign_configured_stamp(_stamp())
        else:
            _check_signed(_stamp())
    assert refused.value.status_code == 503
    assert "misconfigured" not in str(refused.value)


def test_non_advice_unaffected_even_when_signature_is_required(monkeypatch):
    monkeypatch.setenv("ADVICE_RECEIPT_SIGNATURE_REQUIRED", "1")
    monkeypatch.delenv("ADVICE_RECEIPT_VERIFY_PUBLIC_KEY", raising=False)
    assert not contract.check_stamped_receipt({"mm": 4}, tenant_id=TENANT, field_id=FIELD).cited


@pytest.mark.parametrize(
    "value",
    [
        {"source": "ai-agronomist"},
        {"plan": {"source": "service:ai_agronomist"}},
        {"advice_receipt_ids": [RECEIPT]},
        {"note": f"ai–advice : {RECEIPT}"},
        {"note": f"ai_advice : {RECEIPT}"},
    ],
    ids=["supervisor-source", "nested-source", "plural", "unicode-dash", "space"],
)
def test_advice_aliases_cannot_drop_the_receipt_requirement(value):
    assert contract.advice_citation(value).cited
    with pytest.raises(contract.AdviceReceiptRefused):
        contract.check_stamped_receipt(value, tenant_id=TENANT, field_id=FIELD)


def test_multiple_declared_advice_receipts_are_ambiguous():
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        contract.advice_citation(
            {"advice_receipt_ids": [RECEIPT, "7f1f8f0e-5d0a-4c55-9d55-0000000a0055"]}
        )
    assert refused.value.reason == "ambiguous_receipt"


def test_unrelated_source_labels_still_are_not_advice():
    assert not contract.advice_citation({"source": "soil-service"}).cited


def test_signer_and_verifier_misconfiguration_cannot_downgrade(monkeypatch, receipt_signature_keys):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    other = Ed25519PrivateKey.generate()
    monkeypatch.setenv(
        "ADVICE_RECEIPT_VERIFY_PUBLIC_KEY", other.public_key().public_bytes_raw().hex()
    )
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        contract.sign_configured_stamp(_stamp())
    assert refused.value.status_code == 503
    monkeypatch.delenv("ADVICE_RECEIPT_VERIFY_PUBLIC_KEY")
    monkeypatch.setenv("ADVICE_RECEIPT_SIGNATURE_REQUIRED", "0")
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        _check_signed(_stamp())
    assert refused.value.status_code == 503


def test_one_key_alone_never_falls_back_to_an_unsigned_or_unchecked_stamp(
    monkeypatch, receipt_signature_keys
):
    """With the switch off: a reader without the public key, and an owner without the seed."""
    signed = contract.sign_configured_stamp(_stamp())
    monkeypatch.setenv("ADVICE_RECEIPT_SIGNATURE_REQUIRED", "0")
    monkeypatch.delenv("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY")
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        contract.sign_configured_stamp(_stamp())
    assert refused.value.status_code == 503
    monkeypatch.delenv("ADVICE_RECEIPT_VERIFY_PUBLIC_KEY")
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        _check_signed(signed)
    assert refused.value.status_code == 503
    assert contract.sign_configured_stamp(_stamp()) == _stamp(), "neither key: as before"


@pytest.mark.parametrize(
    "carrier",
    [
        [{"advice_receipt_id": RECEIPT}],
        f"ai_advice:{RECEIPT}",
        type("Command", (contract.BaseModel,), {"model_config": {"extra": "allow"}})(
            advice_receipt_id=RECEIPT
        ),
    ],
    ids=["list", "text", "model"],
)
def test_a_carrier_that_is_no_object_cannot_hide_a_citation(carrier):
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        contract.check_stamped_receipt(carrier, tenant_id=TENANT, field_id="F1")
    assert refused.value.reason == "owner_verification_missing"
    assert not contract.check_stamped_receipt(["open"], tenant_id=TENANT, field_id="F1").cited


@pytest.mark.parametrize("word", ["maybe", "required", "2"])
def test_an_unknown_signature_switch_is_not_read_as_off(monkeypatch, word):
    monkeypatch.setenv("ADVICE_RECEIPT_SIGNATURE_REQUIRED", word)
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        contract.sign_configured_stamp(_stamp())
    assert refused.value.status_code == 503


@pytest.mark.parametrize(
    "block",
    [{**_stamp(), "payload_hash": "a" * 5000}, {**_stamp(), "more": "x"}, {"event_id": RECEIPT}],
    ids=["long", "extra", "short"],
)
def test_only_the_nine_short_fields_are_signed(receipt_signature_keys, block):
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        contract.sign_configured_stamp(block)
    assert refused.value.reason == "receipt_signature_invalid"


# ── a receipt sealed to one body, its age, and a change of keys ─────────────────────────────


class _Arrived(contract.KeepsUndeclaredKeys):
    field_id: str | None = None
    decision_value: dict = {}


def _arrive(body):
    """What decision-service makes of the bytes on the wire."""
    return contract.check_decision_receipt(
        _Arrived.model_validate_json(json.dumps(body)), "decision_value", tenant_id=TENANT
    )


@pytest.mark.parametrize("carrier_key", ["decision_value", "command"])
async def test_the_platform_seals_the_body_it_sends(platform, monkeypatch, carrier_key):
    """Signed by the owner's own client, checked from the wire by the reader's own check."""
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    _, client, posted, _ = platform
    owner = Ed25519PrivateKey.generate()
    monkeypatch.setenv("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY", owner.private_bytes_raw().hex())
    monkeypatch.setenv(
        "ADVICE_RECEIPT_VERIFY_PUBLIC_KEY", owner.public_key().public_bytes_raw().hex()
    )
    signed = contract.sign_configured_stamp(_stamp())
    cited = {"advice_receipt_id": RECEIPT, "advice_audit_receipt": signed, "mm": 12.5, "né": [None]}
    body = client.AdviceChecked({"field_id": FIELD, carrier_key: cited, "valid_until": None})
    send = client.record_decision if carrier_key == "decision_value" else None
    await (send or client.record_dispatch_decision)(body, tenant_id=TENANT)

    model = type("Arrived", (contract.KeepsUndeclaredKeys,), {"__annotations__": {}})
    wire = json.dumps(posted[0][1])
    arrived = model.model_validate_json(wire)
    object.__setattr__(arrived, "field_id", FIELD)
    object.__setattr__(arrived, carrier_key, json.loads(wire)[carrier_key])
    citation = contract.check_decision_receipt(arrived, carrier_key, tenant_id=TENANT)
    assert citation.receipt_id == RECEIPT


@pytest.mark.parametrize(
    "change",
    [
        {"decision_value": {"mm": 999}},
        {"decision_id": "another"},
        {"created_by": "someone"},
        {"note": None},
    ],
)
def test_a_sealed_receipt_cannot_be_moved_to_another_decision(receipt_signature_keys, change):
    signed = contract.sign_configured_stamp(_stamp())
    value = {"advice_receipt_id": RECEIPT, "advice_audit_receipt": signed, "mm": 12}
    sealed = contract.seal_body({"field_id": FIELD, "decision_value": value}, "decision_value")
    assert _arrive(sealed).receipt_id == RECEIPT
    moved = {**sealed, **change}
    if "decision_value" in change:
        moved["decision_value"] = {**sealed["decision_value"], **change["decision_value"]}
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        _arrive(moved)
    assert refused.value.reason == "receipt_sealed_for_another_body"
    # Another digest beside the owner's signature is no way round it.
    stamp = moved["decision_value"]["advice_audit_receipt"]
    moved["decision_value"]["advice_audit_receipt"] = {
        **stamp,
        contract.BODY_DIGEST: contract._body_digest(moved, "decision_value"),
    }
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        _arrive(moved)
    assert refused.value.reason == "receipt_signature_invalid"


def test_sealing_changes_nothing_while_stamps_are_not_signed():
    for value in [{"mm": 1}, {"advice_receipt_id": RECEIPT, "advice_audit_receipt": _stamp()}]:
        body = {"field_id": FIELD, "decision_value": value}
        assert contract.seal_body(body, "decision_value") is body
        _arrive(body)
    assert contract.seal_body({"command": None}, "command") == {"command": None}


def _dated(when):
    return contract.sign_configured_stamp(_stamp(occurred_at=when))


def test_the_age_limit_is_the_owners_and_off_by_default(monkeypatch, receipt_signature_keys):
    now = datetime.now(UTC)
    old = _dated((now - timedelta(days=400)).isoformat())
    _check_signed(old)
    monkeypatch.setenv("ADVICE_RECEIPT_MAX_AGE_SECONDS", "3600")
    _check_signed(_dated((now - timedelta(minutes=59)).isoformat()))
    _check_signed(_dated((now + timedelta(seconds=30)).isoformat()))  # the clocks differ a little
    for when, reason in [
        ((now - timedelta(minutes=61)).isoformat(), "receipt_expired"),
        ((now + timedelta(minutes=5)).isoformat(), "receipt_time_in_the_future"),
        (now.replace(tzinfo=None).isoformat(), "receipt_time_invalid"),
        ("yesterday", "receipt_time_invalid"),
    ]:
        with pytest.raises(contract.AdviceReceiptRefused) as refused:
            _check_signed(_dated(when))
        assert (refused.value.reason, refused.value.status_code) == (reason, 422)


@pytest.mark.parametrize(
    "limit",
    [
        "0",
        "-1",
        "1h",
        "1.5",
        " 60",
        "٦٠",
        "9999999999",
        "irrigation=",
        "irrigation=0",
        "irrigation=60,",
        "irrigation=60,irrigation=90",
        "fertigation=60,fertigation=60",
        "irrigation=60,fertigation=0",
        "irrigation=60,Fertigation=60",
        "irrigation=60,fertigation_plan=60",
        "irrigation=60,planning=60",
        "irrigation=60;soil=90",
        "irigation=60",
        "Irrigation=60",
        "irrigation=60, soil=90",
        "=60",
        "60,90",
    ],
)
def test_an_unreadable_age_limit_is_not_read_as_none(monkeypatch, receipt_signature_keys, limit):
    signed = contract.sign_configured_stamp(_stamp())
    # As bytes: under the C locale the text of the Arabic digits cannot be set at all.
    monkeypatch.setitem(os.environb, b"ADVICE_RECEIPT_MAX_AGE_SECONDS", limit.encode())
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        _check_signed(signed)
    assert refused.value.reason == "receipt_age_configuration_unavailable"
    assert refused.value.status_code == 503


# Oversized legacy general settings are capped at the approved 72 hours (ADR-0055).
_BY_KIND = "irrigation=86400,soil=172800,pesticides=172800,other=604800"
_H = 3600


@pytest.mark.parametrize(
    ("sources", "limit"),
    [
        ([{"decision_type": "irrigation"}], 24 * _H),
        ([{"decision_type": " Irrigation_Plan "}], 24 * _H),
        ([{"decision_type": " Fungicide_Application "}], 48 * _H),
        ([{"decision_type": "soil_execution"}], 48 * _H),
        ([{"decision_type": "crop_decision_candidate"}], 72 * _H),
        ([{"decision_type": "energy_saving"}], 72 * _H),  # not listed: the general one
        # A general type says nothing: the operation declared beside or inside it does.
        ([{"decision_type": "recommendation"}], 72 * _H),
        ([{"decision_type": "recommendation"}, {"category": "fertilizer"}], 48 * _H),
        ([{"category": "irrigation"}, {"decision_type": "recommendation"}], 24 * _H),
        ([{"decision_type": "recommendation"}, {"category": "from Monday"}], 72 * _H),
        # Two named: the shorter. None, or one the policy does not know: the shortest.
        ([{"action_type": "irrigation"}, {"decision_type": "soil_execution"}], 24 * _H),
        ([{"decision_type": "crop_twin", "action_type": "open_the_gate"}], 24 * _H),
        ([{"decision_type": "new_kind"}], 24 * _H),
        ([{"decision_type": ["irrigation"]}], 24 * _H),
        ([{"decision_type": None, "action_type": ""}], 24 * _H),
        ([{}, None], 24 * _H),
        # As ``beside`` arrives when a model was changed, or from the platform's own client.
        ([{"sent": {"decision_type": "soil_execution"}, "stored": {}}], 48 * _H),
        ([{"sent": {}, "stored": {"decision_type": "irrigation"}, "category": "soil"}], 24 * _H),
        ([{"beside": {"sent": {"action_type": "fertilizer_rate"}}}], 48 * _H),
    ],
)
def test_advice_lasts_as_long_as_its_operation_allows(
    monkeypatch, receipt_signature_keys, sources, limit
):
    monkeypatch.setenv("ADVICE_RECEIPT_MAX_AGE_SECONDS", _BY_KIND)

    def dated(age):
        return _dated((datetime.now(UTC) - timedelta(seconds=age)).isoformat())

    contract.check_advice_age(dated(limit - 60), *sources)
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        contract.check_advice_age(dated(limit + 60), *sources)
    assert (refused.value.reason, refused.value.status_code) == ("receipt_expired", 422)


def test_a_kind_without_a_general_limit_has_the_shortest(monkeypatch, receipt_signature_keys):
    monkeypatch.setenv("ADVICE_RECEIPT_MAX_AGE_SECONDS", "soil=172800,irrigation=86400")
    two_days = _dated((datetime.now(UTC) - timedelta(hours=30)).isoformat())
    contract.check_advice_age(two_days, {"decision_type": "soil_execution"})
    for other in ("crop_twin", "recommendation", "energy_saving"):
        with pytest.raises(contract.AdviceReceiptRefused):
            contract.check_advice_age(two_days, {"decision_type": other})


def test_a_shorter_general_limit_does_not_shorten_a_named_operation(
    monkeypatch, receipt_signature_keys
):
    monkeypatch.setenv("ADVICE_RECEIPT_MAX_AGE_SECONDS", "soil=172800,irrigation=3600,other=7200")
    day_old = _dated((datetime.now(UTC) - timedelta(hours=24)).isoformat())
    general, named = {"decision_type": "recommendation"}, {"operation_type": "fertilizer_rate"}
    contract.check_advice_age(day_old, general, named)
    # The same through the reader's own check: the kind is read beside the carrier and in it.
    carrier = {contract.RECEIPT_ID_KEY: RECEIPT, contract.RECEIPT_KEY: day_old}
    scope = {"tenant_id": TENANT, "field_id": FIELD, "beside": general}
    contract.check_stamped_receipt({**carrier, **named}, **scope)
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        contract.check_stamped_receipt(carrier, **scope)
    assert refused.value.reason == "receipt_expired"


_LONGER_FOR_SOIL = "irrigation=86400,soil=172800"


@pytest.mark.parametrize(
    ("limits", "hours"),
    [
        (_LONGER_FOR_SOIL, 24),
        ("irrigation=172800,soil=86400", 24),  # whichever of the two is shorter
        ("irrigation=86400,other=172800", 24),  # one of them not listed: the general limit
        ("soil=86400,other=172800", 24),
        ("soil=172800,other=86400", 24),
        (f"{_LONGER_FOR_SOIL},other=3600", 24),  # both listed: the general one says nothing
        (f"{_LONGER_FOR_SOIL},fertigation=3600", 1),  # its own key shortens
        (f"{_LONGER_FOR_SOIL},fertigation=604800", 24),  # and never lengthens
        ("irrigation=172800,soil=86400,fertigation=604800", 24),
        ("fertigation=3600,other=172800", 1),
    ],
)
@pytest.mark.parametrize("name", ["fertigation", " Fertigation_Plan ", "FERTIGATION"])
def test_fertigation_is_an_irrigation_and_of_the_soil(
    monkeypatch, receipt_signature_keys, name, limits, hours
):
    """Water and fertilizer at once: advice about it lasts no longer than about either."""
    monkeypatch.setenv("ADVICE_RECEIPT_MAX_AGE_SECONDS", limits)

    def check(age, carried, beside):
        block = _dated((datetime.now(UTC) - timedelta(hours=hours, minutes=age)).isoformat())
        carrier = {contract.RECEIPT_ID_KEY: RECEIPT, contract.RECEIPT_KEY: block, **carried}
        contract.check_stamped_receipt(carrier, tenant_id=TENANT, field_id=FIELD, beside=beside)

    general = {"decision_type": "recommendation"}
    for named in (
        ({}, {"decision_type": name}),
        ({"operation_type": name}, general),
        ({"category": name}, general),
    ):
        check(-1, *named)
        with pytest.raises(contract.AdviceReceiptRefused) as refused:
            check(1, *named)
        assert refused.value.reason == "receipt_expired"


def test_the_key_of_fertigation_holds_for_nothing_else(monkeypatch, receipt_signature_keys):
    from shared.security.specialty_authority import SPECIALTIES, specialty_for_decision

    monkeypatch.setenv(
        "ADVICE_RECEIPT_MAX_AGE_SECONDS", f"{_LONGER_FOR_SOIL},other=604800,fertigation=3600"
    )
    old = _dated((datetime.now(UTC) - timedelta(hours=23)).isoformat())
    for kind in ("irrigation", "soil_execution", "fertilizer_rate", "recommendation"):
        contract.check_advice_age(old, {"decision_type": kind})
    # Who approves it is another question, and stays as it was.
    assert "fertigation" not in SPECIALTIES
    assert specialty_for_decision("fertigation") == "soil"


async def test_the_platform_refuses_by_kind_before_anything_is_stored(
    platform, monkeypatch, receipt_signature_keys
):
    """The owner signs a stamp without knowing what cites it; the route's step knows."""
    internal, client, posted, _ = platform
    monkeypatch.setenv("ADVICE_RECEIPT_MAX_AGE_SECONDS", _LONGER_FOR_SOIL)
    age = timedelta(hours=30)

    async def resolve(**_scope):
        fields = {**_stamp(), "occurred_at": (datetime.now(UTC) - age).isoformat()}
        return contract.signed_stamp(
            **{k: v for k, v in fields.items() if k not in ("schema", "event_type", "verified_by")}
        )

    monkeypatch.setattr(internal, "resolve_advice_receipt", resolve)

    async def record(kind):
        await client.record_decision(
            {
                "field_id": FIELD,
                "decision_type": kind,
                "decision_value": {"advice_receipt_id": RECEIPT},
            },
            tenant_id=TENANT,
        )

    await record("soil_execution")
    assert len(posted) == 1
    for kind in ("irrigation", "fertigation", " Fertigation_Plan"):
        with pytest.raises(HTTPException) as refused:
            await record(kind)
        assert refused.value.detail["reason"] == "receipt_expired" and len(posted) == 1
    age = timedelta(days=8)  # older than every limit: the owner itself gives no stamp
    with pytest.raises(contract.AdviceReceiptRefused):
        await resolve()


async def test_a_stamp_is_read_with_the_rights_of_the_person_it_is_read_for(monkeypatch):
    """The gate's own reader sees every farm of the tenant; it speaks only where nobody asks."""
    monkeypatch.syspath_prepend(str(ROOT / "services/sahool-platform"))
    importlib.import_module("api.main")
    internal = importlib.import_module("api.routers.internal_service")
    from core.canonical_schemas import UserRole, UserSchema

    monkeypatch.setattr(internal.platform_runtime, "_DB_POOL", None)
    of_the_gate, reader = internal.advice_gate_reader, []

    def gate(tenant_id):
        reader.append(tenant_id)
        return of_the_gate(tenant_id)

    monkeypatch.setattr(internal, "advice_gate_reader", gate)
    scope = {"tenant_id": TENANT, "field_id": FIELD, "receipt_id": RECEIPT}
    person = UserSchema(user_id="7", tenant_id=TENANT, role=UserRole.AGRONOMIST, name_ar="u")
    for named, asked in (({"reader": person}, []), ({}, [TENANT])):
        with pytest.raises((contract.AdviceReceiptRefused, HTTPException)) as unread:
            await internal.resolve_advice_receipt(**scope, **named)
        assert unread.value.status_code == 503 and reader == asked


async def test_the_routes_that_keep_a_citation_say_what_it_is_for(
    platform, monkeypatch, receipt_signature_keys
):
    """Their requests name no kind. Without one the shortest limit would refuse the advice."""
    from api.routers import crop_twin, irrigation_plan
    from core.canonical_schemas import UserRole, UserSchema

    internal, *_ = platform
    monkeypatch.setenv("ADVICE_RECEIPT_MAX_AGE_SECONDS", "irrigation=172800,soil=3600,other=604800")
    monkeypatch.setenv("CROP_TWIN_DIRECT_DECISION_ENABLED", "1")
    monkeypatch.setattr(irrigation_plan, "_auto_persist_enabled", lambda: True)
    user = UserSchema(user_id="7", tenant_id=TENANT, role=UserRole.OWNER, name_ar="u")
    age = timedelta(hours=23)

    async def resolve(**_scope):
        return _dated((datetime.now(UTC) - age).isoformat())

    class Accepted(Exception):
        """The route went on with the citation."""

    async def compose(*_args, **_kwargs):
        raise Accepted

    def compute(*_args, **_kwargs):
        raise Accepted

    monkeypatch.setattr(internal, "resolve_advice_receipt", resolve)
    monkeypatch.setattr(crop_twin, "_compose_state", compose)
    monkeypatch.setattr(irrigation_plan, "compute_irrigation_plan", compute)
    cites = {"field_id": FIELD, "advice_receipt_id": RECEIPT}
    crop = crop_twin.CropDecisionCandidateRequest(crop="wheat", days=[], submit=True, **cites)
    plan = irrigation_plan.IrrigationPlanRequest(forecast=[{"et0_mm": 5.0, "kc": 1.0}], **cites)

    async def asked():
        for call in (
            crop_twin.crop_decision_candidate_endpoint(req=crop, user=user),
            irrigation_plan.irrigation_plan_endpoint(req=plan, user=user),
        ):
            try:
                await call
            except Accepted:
                yield "accepted"
            except HTTPException as refused:
                yield refused.detail["reason"]

    assert [said async for said in asked()] == ["accepted", "accepted"]
    age = timedelta(hours=25)  # a larger environment value cannot extend irrigation to 48h
    assert [said async for said in asked()] == ["accepted", "receipt_expired"]
    age = timedelta(hours=49)
    assert [said async for said in asked()] == ["accepted", "receipt_expired"]


def test_an_age_limit_on_an_unsigned_date_is_not_accepted(monkeypatch):
    monkeypatch.setenv("ADVICE_RECEIPT_MAX_AGE_SECONDS", "3600")
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        _check_signed(_stamp(occurred_at=datetime.now(UTC).isoformat()))
    assert refused.value.status_code == 503


def test_half_a_set_of_keys_accepts_nothing(monkeypatch, receipt_signature_keys):
    """The key before this one never stands alone, nor does a private key without its public one:
    the reader says its keys are unavailable, it does not fall back to an unsigned record. A
    private key alone still signs: whoever verifies without the current public key refuses."""
    signed = contract.sign_configured_stamp(_stamp())
    public = "ADVICE_RECEIPT_VERIFY_PUBLIC_KEY"
    monkeypatch.delenv("ADVICE_RECEIPT_SIGNATURE_REQUIRED")
    monkeypatch.delenv(public)
    assert contract.sign_configured_stamp(_stamp()) == signed
    for block in (signed, _stamp()):  # the private key alone
        with pytest.raises(contract.AdviceReceiptRefused) as refused:
            _check_signed(block)
        assert refused.value.status_code == 503
    # The key that signs is the one before, and nobody named the current one.
    own = receipt_signature_keys.public_key().public_bytes_raw().hex()
    monkeypatch.setenv("ADVICE_RECEIPT_VERIFY_PREVIOUS_PUBLIC_KEY", own)
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        contract.sign_configured_stamp(_stamp())
    assert refused.value.status_code == 503
    monkeypatch.delenv("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY")
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        contract.sign_configured_stamp(_stamp())
    assert refused.value.status_code == 503
    for block in (signed, _stamp()):  # the key before this one alone
        with pytest.raises(contract.AdviceReceiptRefused) as refused:
            _check_signed(block)
        assert refused.value.status_code == 503


def test_keys_change_without_a_gap_and_the_old_one_can_be_withdrawn(
    monkeypatch, receipt_signature_keys
):
    from cryptography.hazmat.primitives.asymmetric.ed25519 import Ed25519PrivateKey

    old, new = receipt_signature_keys, Ed25519PrivateKey.generate()
    before = contract.sign_configured_stamp(_stamp())
    # The new key first, beside the old one: the platform goes on signing with the old one,
    # which every reader accepts, whether it has the new key yet or not.
    monkeypatch.setenv(
        "ADVICE_RECEIPT_VERIFY_PUBLIC_KEY", new.public_key().public_bytes_raw().hex()
    )
    previous = "ADVICE_RECEIPT_VERIFY_PREVIOUS_PUBLIC_KEY"
    monkeypatch.setenv(previous, old.public_key().public_bytes_raw().hex())
    _check_signed(before)
    between = contract.sign_configured_stamp(_stamp())
    assert between == before
    # A key that is neither of the two signs nothing.
    stranger = Ed25519PrivateKey.generate().private_bytes_raw().hex()
    with monkeypatch.context() as wrong:
        wrong.setenv("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY", stranger)
        with pytest.raises(contract.AdviceReceiptRefused) as refused:
            contract.sign_configured_stamp(_stamp())
        assert refused.value.status_code == 503
    # Then the platform signs with the new one.
    monkeypatch.setenv("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY", new.private_bytes_raw().hex())
    after = contract.sign_configured_stamp(_stamp())
    _check_signed(after)
    monkeypatch.delenv(previous)
    _check_signed(after)
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        _check_signed(before)
    assert refused.value.reason == "receipt_signature_invalid"
    # Withdrawn, the old one signs nothing either.
    with monkeypatch.context() as late:
        late.setenv("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY", old.private_bytes_raw().hex())
        with pytest.raises(contract.AdviceReceiptRefused) as refused:
            contract.sign_configured_stamp(_stamp())
        assert refused.value.status_code == 503
    # The previous key alone is half a setting: nothing is signed or accepted by it.
    monkeypatch.delenv("ADVICE_RECEIPT_VERIFY_PUBLIC_KEY")
    monkeypatch.setenv(previous, old.public_key().public_bytes_raw().hex())
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        contract.sign_configured_stamp(_stamp())
    assert refused.value.status_code == 503
    monkeypatch.delenv("ADVICE_RECEIPT_SIGNING_PRIVATE_KEY")
    monkeypatch.setenv("ADVICE_RECEIPT_SIGNATURE_REQUIRED", "0")
    with pytest.raises(contract.AdviceReceiptRefused) as refused:
        _check_signed(_stamp())
    assert refused.value.status_code == 503


@pytest.mark.parametrize(
    ("kind", "hours"),
    [
        ("irrigation", 24),
        ("fertigation", 24),
        ("soil_execution", 48),
        ("fungicide_application", 48),
        ("recommendation", 72),
        ("unknown", 24),
    ],
)
def test_age_configuration_cannot_exceed_approved_ceiling(
    monkeypatch, receipt_signature_keys, kind, hours
):
    """The one global value and a missing specialty must observe the owner's ceilings too."""
    monkeypatch.setenv("ADVICE_RECEIPT_MAX_AGE_SECONDS", "604800")
    source = {"decision_type": kind}
    for margin in (-60, 60):
        when = datetime.now(UTC) - timedelta(hours=hours, seconds=margin)
        if margin < 0:
            contract.check_advice_age(_dated(when.isoformat()), source)
        else:
            with pytest.raises(contract.AdviceReceiptRefused) as refused:
                contract.check_advice_age(_dated(when.isoformat()), source)
            assert refused.value.reason == "receipt_expired"


def test_signed_farm_age_limits_are_checked_at_execution(monkeypatch, receipt_signature_keys):
    persistence = importlib.import_module("services.decision-service.persistence")
    policy = {
        "farm_id": "farm-1",
        "version": 4,
        "value": {"irrigation": 2, "soil": 48, "pesticides": 5},
    }
    monkeypatch.delenv("ADVICE_RECEIPT_MAX_AGE_SECONDS", raising=False)
    assert contract.farm_age_snapshot(policy) is None
    monkeypatch.setenv("ADVICE_RECEIPT_MAX_AGE_SECONDS", "irrigation=86400,soil=7200,other=259200")
    block = contract.signed_stamp(
        farm_age_policy=contract.farm_age_snapshot(policy),
        event_id=RECEIPT,
        tenant_id=TENANT,
        field_id=FIELD,
        payload_hash="b" * 64,
        occurred_at=(datetime.now(UTC) - timedelta(hours=3)).isoformat(),
        advisory_validation_status=None,
    )
    snapshot = json.loads(block[contract.FARM_AGE_KEY])
    assert snapshot["version"] == 4 and snapshot["farm_id"] == "farm-1"
    assert snapshot["value"] == policy["value"]
    assert snapshot["effective_seconds"]["soil"] == 7200
    assert snapshot["effective_seconds"]["irrigation"] == 7200
    carrier = {contract.RECEIPT_ID_KEY: RECEIPT, contract.RECEIPT_KEY: block}
    for name in ("irrigation", "fertigation", "fertilizer_rate"):
        with pytest.raises(contract.AdviceReceiptRefused) as refused:
            contract.check_stamped_receipt(
                {**carrier, "decision_type": name, "advice_max_age_hours": {"irrigation": 24}},
                tenant_id=TENANT,
                field_id=FIELD,
            )
        assert refused.value.reason == "receipt_expired"
    with pytest.raises(contract.AdviceReceiptRefused) as changed:
        _check_signed({**block, contract.FARM_AGE_KEY: "{}"})
    assert changed.value.reason == "receipt_signature_invalid"
    body = contract.seal_body(
        {"field_id": FIELD, "decision_type": "recommendation", "decision_value": carrier},
        "decision_value",
    )
    assert persistence._stored_advice_refusal(body, tenant_id=TENANT) is None
    assert persistence._stored_advice_refusal(
        body, tenant_id=TENANT, plan_operation="irrigation"
    ) == {"status": "conflict", "reason": "receipt_expired"}
    assert persistence._plan_advice_check(body, tenant_id=TENANT, plan_operation="close_valve") == {
        "refusal": None,
        "question": None,
    }
    question = persistence._advice_field_question(
        body, plan_operation="recommendation", vouched=None
    )["question"]
    assert question["farm_age_revision"] == contract.farm_age_revision(block[contract.FARM_AGE_KEY])
    policy["version"] += 1
    assert question["farm_age_revision"] != contract.farm_age_revision(
        contract.farm_age_snapshot(policy)
    )


@pytest.mark.unit
def test_general_farm_ceiling_covers_every_specialty_without_a_control(monkeypatch):
    import json

    from shared.ai.advice_audit_receipt import ADVICE_MAX_AGE_HOURS, farm_age_snapshot
    from shared.security.specialty_authority import SPECIALTIES

    monkeypatch.setenv("ADVICE_RECEIPT_MAX_AGE_SECONDS", "other=259200,energy=1800")
    snapshot = farm_age_snapshot({"farm_id": "f", "version": 1, "value": {"other": 1}})
    limits = json.loads(snapshot)["effective_seconds"]
    for kind in SPECIALTIES - ADVICE_MAX_AGE_HOURS.keys():
        assert limits[kind] <= 3600
    assert limits["energy"] == 1800
    assert limits["irrigation"] == 86400
    monkeypatch.setenv("ADVICE_RECEIPT_MAX_AGE_SECONDS", "other=3600,energy=21600")
    for edit in ({}, {"irrigation": 1}):
        snapshot = farm_age_snapshot({"farm_id": "f", "version": 2, "value": edit})
        assert json.loads(snapshot)["effective_seconds"]["energy"] == 21600
