"""ARCH-03 — moving the candidate identity rule out of the route changed no byte of it.

The digest, lineage id and decision id of an irrigation candidate were computed inline in the
field route. They are now ``seal_irrigation_candidate`` in the policy module. The expected
values below were produced by the inline code at commit 14101227a (before the move) for the
fixed inputs in this file, so a change to key order, separators, the fields covered by the
digest, or the Arabic wording that is part of it fails here.

Scope: this pins the candidate's identity and serialisation for fixed inputs. It does not
exercise the route's I/O, and the split of ``recommend_irrigation`` itself into policy and
presentation is not done by this change.
"""

from __future__ import annotations

import hashlib
import json
import sys
from pathlib import Path

import pytest

pytestmark = pytest.mark.unit

ROOT = Path(__file__).resolve().parents[1]
for entry in (str(ROOT), str(ROOT / "services" / "sahool-platform")):
    if entry not in sys.path:
        sys.path.insert(0, entry)

from api.irrigation_recommendation_policy import (  # noqa: E402
    irrigation_candidate_record,
    seal_irrigation_candidate,
)

REC = {
    "should_irrigate": True,
    "trigger_reason": "depletion_exceeds_raw",
    "net_irrigation_mm": 23.4,
    "target_refill_mm": 31.0,
    "urgency": "high",
    "timing_ar": "اروِ فجراً قبل ارتفاع الحرارة؛ مطر متوقَّع 2.5 مم لا يكفي.",
    "rationale_ar": "الاستنزاف 41.2 مم تجاوز الحدّ المتاح 33 مم.",
    "forecast_hold": False,
    "policy": {"name": "fao56", "version": 3},
    "requires_expert_review": False,
}
KW = {
    "field_id": "fld_golden_1",
    "season_id": "sea_golden_1",
    "confidence": 0.72,
    "evidence_ids": ["ev_b", "ev_a"],
    "et0_snapshot_id": "wx_snap_9",
    "et0_product": {"source": "open-meteo", "method": "fao56_pm"},
    "weather_valid_time": "2026-11-30T06:00:00+00:00",
    "taw_source": "soil_profile",
    "applied_status": "reported",
}
TENANT = "11111111-1111-4111-8111-111111111111"
MANUAL = {
    "specification_id": "spec_1",
    "declared_at": "2026-11-30T05:00:00+00:00",
    "content_digest": "ab" * 32,
}
# (content_digest, decision_id, sha256 of the sealed candidate serialised in insertion order)
BEFORE_THE_MOVE = {
    False: (
        "bba1216e2837efd60b79c96f9749b99484d3b91bd75e3c638620c77ee0298cc3",
        "dec_irr_c45e87bc9e67309fe35be89f",
        "1d1945584f24fa4d5fb47f7c623845e0068bae107630f2996723f40715773277",
    ),
    True: (
        "4f335223267a1276281ff0668e90d2c3aec71e5118f869127fa4f652cc7d4d05",
        "dec_irr_e783964d49384f32574344c4",
        "fcf87af9f5041e23952c7b1f9076cdc93df30b48522d6c556933925f0253db9e",
    ),
}


def _sealed(*, manual: bool, rec: dict = REC, tenant: str = TENANT) -> tuple[dict, str]:
    candidate = irrigation_candidate_record(rec, **KW)
    if manual:
        candidate["manual_execution_source"] = dict(MANUAL)
    return candidate, seal_irrigation_candidate(
        candidate, tenant_key=tenant, field_id=KW["field_id"]
    )


@pytest.mark.parametrize("manual", [False, True])
def test_digest_lineage_decision_id_and_serialisation_match_the_inline_code(manual):
    candidate, decision_id = _sealed(manual=manual)
    digest, expected_id, serialised = BEFORE_THE_MOVE[manual]
    assert candidate["content_digest"] == digest
    assert candidate["candidate_lineage_id"] == "irr_" + digest[:16]
    assert decision_id == expected_id
    # Insertion order is part of what the registrar stores; the identity keys come last.
    assert list(candidate)[-2:] == ["content_digest", "candidate_lineage_id"]
    assert (
        hashlib.sha256(json.dumps(candidate, ensure_ascii=False).encode()).hexdigest() == serialised
    )


@pytest.mark.parametrize("field", ["timing_ar", "rationale_ar"])
def test_the_arabic_wording_is_part_of_the_identity(field):
    # The counter-review's point: presentation text cannot be moved or reworded freely,
    # because it is inside the digest and therefore inside the decision id.
    _, baseline = _sealed(manual=False)
    candidate, decision_id = _sealed(manual=False, rec={**REC, field: REC[field] + " "})
    assert decision_id != baseline
    assert candidate["content_digest"] != BEFORE_THE_MOVE[False][0]


def test_identical_content_is_a_replay_and_the_tenant_scopes_the_decision_id():
    first, first_id = _sealed(manual=False)
    second, second_id = _sealed(manual=False)
    assert (first, first_id) == (second, second_id)
    other, other_id = _sealed(manual=False, tenant="22222222-2222-4222-8222-222222222222")
    assert other["content_digest"] == first["content_digest"] and other_id != first_id


def test_the_route_has_one_identity_rule_and_it_is_the_policy_function():
    route = (ROOT / "services/sahool-platform/api/routers/irrigation_recommendation.py").read_text(
        encoding="utf-8"
    )
    assert "seal_irrigation_candidate(" in route
    assert '"dec_irr_"' not in route and '"irr_"' not in route
