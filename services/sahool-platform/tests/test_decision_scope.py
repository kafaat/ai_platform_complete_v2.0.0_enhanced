"""Identity and scope checks added above the v1 field-state contract."""

from dataclasses import replace

import pytest
from core.canonical_field_state import DecisionScope, compose_canonical_field_state
from core.decision_firewall import from_context_bundle
from core.field_context_coordinator import FieldContextCoordinator

SCOPE = DecisionScope("t1", "farm", "f", "s", "boundary-1", "policy-1")


@pytest.mark.parametrize(
    "key", ("farm_id", "tenant_id", "field_id", "season_id", "material_digest", "policy_digest")
)
def test_snapshot_tracks_owner_changes(key):
    args = dict(as_of_time="2026-12-01T00:00:00Z", evidence_digests={"soil": "one"})
    assert SCOPE.snapshot_id(**args) != replace(SCOPE, **{key: "other"}).snapshot_id(**args)
    if key.endswith("_id"):
        with pytest.raises(ValueError, match="scope_mismatch"):
            SCOPE.check({key: "other"})


def test_existing_digest_unchanged_and_wrong_tenant_product_excluded():
    args = dict(
        field_id="f",
        season_id="s",
        as_of_time="now",
        soil={"schema_version": "canonical_soil_state.v1", "tenant_id": "t1"},
    )
    old = compose_canonical_field_state(**args)
    assert compose_canonical_field_state(**args, tenant_id="t1") == old
    other = compose_canonical_field_state(**args, tenant_id="t2")
    assert other.soil is None and "soil" not in other.evidence_digests
    assert "soil_tenant_scope_mismatch" in other.limitations


def test_reference_or_string_true_cannot_become_a_measurement():
    coord = FieldContextCoordinator()
    with pytest.raises(ValueError, match="scope_mismatch"):
        coord.assemble("f", [{"kind": "lab", "payload": {"field_id": "z", "verified": True}}])
    bundle = coord.assemble(
        "f",
        [
            {"kind": "lab", "payload": {"verified": "false"}},
            {"kind": "kg", "payload": {"verified": True}},
        ],
    )
    bundle.signals.extend(bundle.annotations)
    assert from_context_bundle(bundle).recommendation_inputs() == {}
