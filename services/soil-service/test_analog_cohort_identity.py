import pytest
from p3_products import build_analog_field_product

from shared.contracts.soil.p3 import AnalogFieldCandidate, AnalogFieldRequest


def _request(ids):
    return AnalogFieldRequest(
        tenant_id="synthetic-tenant-a",
        field_id="target-field",
        target_features={"terrain": {"slope": 1}},
        candidates=[
            AnalogFieldCandidate(
                field_id=field_id,
                terrain={"slope": 1},
                trusted_properties={"clay_pct": value},
                evidence_quality=0.9,
            )
            for field_id, value in zip(ids, [20, 30, 40], strict=False)
        ],
        requested_properties=["clay_pct"],
    )


@pytest.mark.parametrize(
    "ids,reason",
    [
        (["peer-a", "peer-a", "peer-a"], "duplicate_analog_field"),
        (["peer-a", "peer-b", "target-field"], "target_in_analog_cohort"),
        (["peer-a", "peer-b", ""], "invalid_analog_field_id"),
        (["peer-a", "peer-b", " peer-a "], "invalid_analog_field_id"),
    ],
)
def test_ambiguous_cohort_never_produces_an_estimate(ids, reason):
    with pytest.raises(ValueError, match=reason):
        build_analog_field_product(_request(ids))


def test_distinct_peer_fields_still_produce_an_estimate():
    result = build_analog_field_product(_request(["peer-a", "peer-b", "peer-c"]))
    assert result.estimates[0].status == "estimated"
    assert result.estimates[0].estimated_value == pytest.approx(30)
    assert result.estimates[0].cohort_size == 3
    assert len({row["cohort_member"] for row in result.anonymized_cohort}) == 3
    assert "reclamation_execution" in result.blocked_use


def test_insufficient_distinct_cohort_remains_unestimated():
    result = build_analog_field_product(_request(["peer-a", "peer-b"]))
    assert result.out_of_domain
    assert result.estimates[0].estimated_value is None
    assert result.estimates[0].cohort_size == 2


def test_invalid_cohort_never_reaches_owner_store(monkeypatch):
    import asyncio
    from unittest.mock import AsyncMock

    from fastapi import HTTPException
    from routers import p3_products as route

    save = AsyncMock()
    monkeypatch.setattr(route, "_scope", AsyncMock(return_value="synthetic-tenant-a"))
    monkeypatch.setattr(route.p3_store, "save", save)
    with pytest.raises(HTTPException) as exc:
        asyncio.run(route.analog("target-field", _request(["peer-a"] * 3), "token"))
    assert exc.value.status_code == 422
    assert exc.value.detail == "duplicate_analog_field"
    save.assert_not_called()
