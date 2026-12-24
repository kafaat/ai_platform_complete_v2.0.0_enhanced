"""v26 workstream 06: both SOR modes reconcile outcome labels against the sealed recommendation.

Pre-cutover the platform writes; after cutover decision-service is the only writer. In both, a
client predicted_yield_t_ha that contradicts the stored recommendation is refused (422) by the
same reconciler, and after cutover an unverified label is never forwarded as authoritative.
"""

from pathlib import Path

import pytest
from core.outcome_reconciler import (
    OutcomeLabelConflict,
    authoritative_outcome_label_refusal,
    reconcile_recommendation_outcome_labels,
)

ROUTER = Path(__file__).resolve().parents[1] / "api/routers/recommendations.py"
SEALED = {"field_id": "f1", "crop": "wheat", "recommendation": {"predicted_yield_t_ha": 3.2}}


def _labels(stored, predicted=None, matured=False, actual=None, crop="wheat"):
    return reconcile_recommendation_outcome_labels(
        stored=stored,
        client_predicted=predicted,
        client_matured=matured,
        actual=actual,
        crop=crop,
        field_id="f1",
    )


@pytest.mark.unit
def test_contradicting_prediction_is_refused_by_the_shared_reconciler():
    with pytest.raises(OutcomeLabelConflict) as exc:
        _labels(SEALED, predicted=9.9)
    assert exc.value.detail["code"] == "predicted_yield_mismatch"


@pytest.mark.unit
def test_sealed_prediction_is_authoritative_and_accepted():
    labels = _labels(SEALED, predicted=3.2)
    assert labels["prediction_source"] == "stored_recommendation"
    assert authoritative_outcome_label_refusal(labels) is None
    absent = _labels(SEALED)  # filled from the sealed recommendation
    assert (
        absent["predicted_yield_t_ha"] == 3.2
        and authoritative_outcome_label_refusal(absent) is None
    )


@pytest.mark.unit
def test_unverified_labels_are_not_authoritative_after_cutover():
    assert authoritative_outcome_label_refusal(_labels(None, predicted=4.0)) == (
        "unverified_predicted_yield_not_authoritative"
    )
    # Maturity claimed for a crop without a lag window cannot be derived from timestamps.
    claimed = _labels({**SEALED, "crop": "qat"}, matured=True, actual=1.0, crop="qat")
    assert claimed["maturity_source"] == "client_unverified"
    assert authoritative_outcome_label_refusal(claimed) == "unverified_maturity_not_authoritative"
    # "Not matured" promotes nothing, so it is not refused.
    pending = _labels({**SEALED, "crop": "qat"}, crop="qat")
    assert authoritative_outcome_label_refusal(pending) is None


def _branches() -> tuple[str, str]:
    text = ROUTER.read_text(encoding="utf-8")
    body = text[text.index('@router.post("/api/v1/recommendations/outcomes"') :]
    cut = body.index("if mode.strict_decision_service_required:")
    pre = body.index("# Pre-cutover bridge:")
    return body[cut:pre], body[pre:]


@pytest.mark.unit
def test_both_branches_reconcile_before_their_write():
    cutover, legacy = _branches()
    assert cutover.index("await _cutover_outcome_labels(user, req)") < cutover.index(
        "await _mirror_recommendation_outcome_to_service("
    )
    assert 'service_payload["metadata"].update(labels)' in cutover
    text = ROUTER.read_text(encoding="utf-8")
    helper = text[text.index("async def _cutover_outcome_labels(") :]
    helper = helper[: helper.index("\n\n\n")]
    assert helper.index("await _server_outcome_labels(") < helper.index(
        "authoritative_outcome_label_refusal(labels)"
    )
    assert legacy.index("await _server_outcome_labels(conn, req)") < legacy.index(
        "INSERT INTO recommendation_outcomes"
    )


def _sealed_row(**change):
    return {
        **SEALED,
        "farm_id": "farm-1",
        "owner_farm_id": "farm-1",
        "match_count": 1,
        "delivered": True,
        "sealed_season": "s1",
        "owner_season": "s1",
        "season_crops": '["wheat"]',
        "valid_window": True,
        **change,
    }


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"match_count": 2},
        {"field_id": "f2"},
        {"crop": "barley"},
        # The record names no season, so this one is the caller's own claim.
        {"sealed_season": None, "owner_season": None},
        {"sealed_season": None, "season_crops": '["coffee"]'},
        {"sealed_season": None, "valid_window": False},
        {"sealed_season": None, "overlapping_season": True},
        {"delivered": False},
    ],
)
async def test_outcome_refuses_a_scope_the_records_contradict(change):
    from unittest.mock import AsyncMock

    from api.routers import recommendations as r

    req = r.OutcomeRecordRequest(
        field_id="f1", crop="wheat", recommendation_id="r1", season_id="s1"
    )
    conn = AsyncMock(fetchrow=AsyncMock(return_value=_sealed_row(**change)))
    with pytest.raises(r.HTTPException) as exc:
        await r._server_outcome_labels(conn, req)
    assert exc.value.status_code == 422


@pytest.mark.unit
@pytest.mark.asyncio
@pytest.mark.parametrize(
    "change",
    [
        {"farm_id": "farm-2"},
        {"owner_season": None},
        {"season_crops": '["coffee"]'},
        {"season_crops": "[]"},
        {"season_crops": "not-json"},
        {"valid_window": False},
    ],
)
async def test_a_season_the_records_cannot_prove_is_left_out_not_refused(change):
    """The farmer's answer is kept. The phone only sent back our own record's season, so an
    unproved one is dropped, and the answer never reaches learning."""
    from unittest.mock import AsyncMock

    from api.routers import recommendations as r

    req = r.OutcomeRecordRequest(
        field_id="f1", crop="wheat", recommendation_id="r1", season_id="s1"
    )
    conn = AsyncMock(fetchrow=AsyncMock(return_value=_sealed_row(**change)))
    labels = await r._server_outcome_labels(conn, req)
    assert labels["season_id"] is None
    assert labels["season_binding_source"] == "observation_only"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_unbound_outcomes_never_use_the_current_active_season():
    from unittest.mock import AsyncMock

    from api.routers import recommendations as r

    req = r.OutcomeRecordRequest(field_id="f1", crop="wheat", recommendation_id="r1")
    conn = AsyncMock(
        fetchrow=AsyncMock(return_value=_sealed_row(sealed_season=None, owner_season=None))
    )
    assert (await r._server_outcome_labels(conn, req))["season_id"] is None
    assert "status='active'" not in conn.fetchrow.await_args.args[0]


@pytest.mark.unit
@pytest.mark.asyncio
async def test_historical_harvest_matches_measurement_time_and_can_only_repair_null_season():
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    from api.routers import recommendations as r
    from core.canonical_schemas import UserRole, UserSchema

    user = UserSchema("u", "t", UserRole.OWNER, "owner")
    row = _sealed_row(issued_at="2021-01-01T00:00:00+00:00")
    req = r.OutcomeRecordRequest(
        field_id="f1", crop="wheat", recommendation_id="r1", actual_yield_t_ha=3.2004
    )
    old = dict(
        field_id="f1",
        farm_id="farm-1",
        season_id=None,
        crop="wheat",
        match_count=1,
        outcome_id=11,
        actual_yield_t_ha=3.2,
        predicted_yield_t_ha=3.2,
        accepted=True,
        matured_within_lag=True,
    )
    conn = AsyncMock(fetchrow=AsyncMock(side_effect=[old, row]))
    result = await r._record_platform_outcome(conn, req, user, measured_at="2021-06-01")
    assert result["season_repaired"] and result["season_id"] == "s1"
    assert result["outcome_id"] == 11
    assert "AND season_id IS NULL" in conn.execute.await_args.args[0]
    for conflict in (
        {"season_id": "another"},
        {"farm_id": "another"},
        {"field_id": "another"},
        {"crop": "barley"},
        {"match_count": 2},
        {"actual_yield_t_ha": 3.201},
        {"predicted_yield_t_ha": 4.5},
        {"matured_within_lag": False},
    ):
        conn = AsyncMock(fetchrow=AsyncMock(side_effect=[{**old, **conflict}, row]))
        with pytest.raises(r.HTTPException) as exc:
            await r._record_platform_outcome(conn, req, user, measured_at="2021-06-01")
        assert exc.value.status_code in {409, 422}
        conn.execute.assert_awaited_once()
        assert "pg_advisory_xact_lock" in conn.execute.await_args.args[0]

    pending = {**old, "actual_yield_t_ha": None, "matured_within_lag": False}
    conn = AsyncMock(fetchrow=AsyncMock(side_effect=[pending, row]))
    result = await r._record_platform_outcome(conn, req, user, measured_at="2021-06-01")
    assert result["completed_pending"] and result["matured_within_lag"] is True
    assert conn.execute.await_args.args[4] is None  # preserve earlier acceptance
    assert conn.execute.await_args.args[6] == "s1"


@pytest.mark.unit
@pytest.mark.asyncio
async def test_unknown_crop_cannot_self_attest_maturity():
    from unittest.mock import AsyncMock

    from api.routers import recommendations as r

    conn = AsyncMock(
        fetchrow=AsyncMock(return_value=_sealed_row(crop="unknown", season_crops=["unknown"]))
    )
    req = r.OutcomeRecordRequest(
        field_id="f1",
        crop="unknown",
        recommendation_id="r1",
        actual_yield_t_ha=2,
        matured_within_lag=True,
    )
    with pytest.raises(r.HTTPException) as exc:
        await r._server_outcome_labels(conn, req)
    assert exc.value.status_code == 422
