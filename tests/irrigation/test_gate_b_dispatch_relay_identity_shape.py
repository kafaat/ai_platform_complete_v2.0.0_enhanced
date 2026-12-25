"""An outbox identity must not be silently synthesized by the relay mapper."""

from __future__ import annotations

import sys
from pathlib import Path

import pytest

API = Path(__file__).resolve().parents[2] / "services" / "sahool-platform"
if str(API) not in sys.path:
    sys.path.insert(0, str(API))
# The worker's sibling imports need the API directory on the path, as in its image.
if str(API / "api") not in sys.path:
    sys.path.append(str(API / "api"))

from api.irrigation_dispatch_relay_worker import build_reservation_dispatch_ingest  # noqa: E402

REQUESTED = "irrigation.reservation.dispatch_requested"
FAILED = "irrigation.reservation.dispatch_failed"


@pytest.mark.parametrize("value", ["reservation-1", {"reservation-1": True}, 0, False, [1], [" "]])
def test_invalid_reservation_identity_list_is_not_coerced(value):
    with pytest.raises(ValueError, match="INVALID_RESERVATION_IDS"):
        build_reservation_dispatch_ingest(
            event_type=REQUESTED, source_event_id="event-1", payload={"reservation_ids": value}
        )


@pytest.mark.parametrize("value", [[], "", ["not", "an", "object"]])
def test_invalid_payload_is_not_replaced_with_empty_object(value):
    with pytest.raises(ValueError, match="INVALID_DISPATCH_PAYLOAD"):
        build_reservation_dispatch_ingest(
            event_type=REQUESTED, source_event_id="event-1", payload=value
        )


@pytest.mark.parametrize("value", [42, True, {"id": "event-1"}])
def test_source_event_identity_is_never_stringified(value):
    with pytest.raises(ValueError, match="MISSING_SOURCE_EVENT_ID"):
        build_reservation_dispatch_ingest(event_type=REQUESTED, source_event_id=value, payload={})


def test_valid_requested_identity_list_is_preserved_without_mutation():
    payload = {"reservation_ids": ["reservation-1", "reservation-2"], "evaluation_id": "eval-1"}
    mapped = build_reservation_dispatch_ingest(
        event_type=REQUESTED, source_event_id="event-1", payload=payload
    )
    assert mapped["source_event_id"] == "event-1"
    assert mapped["reservation_ids"] == payload["reservation_ids"]
    assert mapped["reservation_ids"] is not payload["reservation_ids"]
    assert mapped["raw_payload"] == payload


def test_sparse_failure_notice_stays_compatible():
    payload = {"execution_request_ref": "event-1", "reason": "nak"}
    mapped = build_reservation_dispatch_ingest(
        event_type=FAILED, source_event_id="event-2", payload=payload
    )
    assert mapped["reservation_ids"] == []
    assert mapped["raw_payload"] == payload
