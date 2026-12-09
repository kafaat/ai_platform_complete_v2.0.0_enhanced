"""Envelope edges that the lab's mutation run on #1790 (receipt 1790-v1) found unpinned.

Each test names the surviving mutation it kills:

- A2: an unproven selected scene (``selected_imagery_scene_verified`` missing or None)
  must still be named, not only an explicit ``False``.
- A6: a claimed execution of a tool the registry does not know must require review,
  not only a known tool that needs approval.
- A7: a selected-day request that found no qualifying measurement must say so in its
  limitations, not fall through to "generation disabled".
"""

from __future__ import annotations

import pytest

from services.ai_agronomist.advisory_contract import build_advisory_envelope

pytestmark = pytest.mark.unit

_GOOD = {
    "answer_ar": "الحقل ضمن المدى الطبيعيّ لمؤشّر NDVI مع رطوبة كافية.",
    "confidence": 0.82,
    "evidence_ids": ["ndvi:2026-06", "weather:nasa_power"],
    "pending_approvals": [],
    "generation_provider": "openrouter",
    "rag_available": True,
    "rag_unavailable_reason": None,
    "audit_event": {"status": "recorded", "persisted": True},
}


@pytest.mark.parametrize("verified", [None, "missing"], ids=["none", "absent"])
def test_a_selected_scene_that_is_not_proven_is_named_unverified(verified):
    response = {**_GOOD, "selected_imagery_date": "2026-09-14"}
    if verified != "missing":
        response["selected_imagery_scene_verified"] = verified
    env = build_advisory_envelope(response)
    assert "imagery_date_unverified" in env["evidence_missing"], env


def test_a_verified_scene_is_not_named_unverified():
    env = build_advisory_envelope(
        {
            **_GOOD,
            "selected_imagery_date": "2026-09-14",
            "selected_imagery_scene_verified": True,
            "selected_imagery_measurements_available": True,
        }
    )
    assert "imagery_date_unverified" not in env["evidence_missing"], env


def test_a_claimed_execution_of_an_unknown_tool_requires_review():
    env = build_advisory_envelope(
        {**_GOOD, "tool_calls": [{"tool": "not_a_registered_tool", "outcome": "executed"}]}
    )
    assert "tool_execution_claim_requires_review" in env["evidence_missing"], env


def test_a_claimed_execution_of_a_known_read_only_tool_needs_no_review():
    env = build_advisory_envelope(
        {**_GOOD, "tool_calls": [{"tool": "get_field_state", "outcome": "executed"}]}
    )
    assert "tool_execution_claim_requires_review" not in env["evidence_missing"], env


def test_insufficient_dated_evidence_is_labelled_in_the_limitations():
    response = {
        **_GOOD,
        "generation_provider": None,
        "generation_status": "insufficient_dated_evidence",
    }
    env = build_advisory_envelope(response)
    assert "imagery_date_measurements_unavailable" in env["limitations"], env
    assert "generation_disabled_evidence_only" not in env["limitations"], env
