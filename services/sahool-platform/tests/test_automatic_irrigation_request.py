"""What the recommendation route refuses before it reads anything, for an automatic run (ADR-0060).

No database: the connection fails the test when touched. The sealed path runs on PostgreSQL and a
real decision-service in tests_v9/test_automatic_run_source_live_pg.py.
"""

from __future__ import annotations

from datetime import UTC, datetime, timedelta

import api.main  # noqa: F401
import pytest
from api.irrigation_models import FieldIrrigationRequest
from api.routers import irrigation_recommendation as route
from core.canonical_schemas import UserRole, UserSchema
from fastapi import HTTPException

from shared.automatic_irrigation_run import FLAG

pytestmark = pytest.mark.unit
TENANT = "11111111-1111-1111-1111-111111111111"


def automatic(**changes):
    now = datetime.now(UTC)
    return {
        "season_id": "s-1",
        "valid_from": now + timedelta(minutes=5),
        "valid_until": now + timedelta(hours=8),
        **changes,
    }


def manual():
    now = datetime.now(UTC)
    return {
        "season_id": "s-1",
        "system_id": "pivot-1",
        "irrigated_area_ha": 4.0,
        "application_efficiency": 0.8,
        "source_reference": "farm survey 17",
        "observed_at": now - timedelta(days=1),
        "valid_from": now,
        "valid_until": now + timedelta(hours=1),
    }


async def ask(monkeypatch, role=UserRole.MANAGER, **body):
    def no_connection(*_args, **_kwargs):
        raise AssertionError("the request reached the database")

    monkeypatch.setattr(route, "tenant_connection", no_connection)
    user = UserSchema(user_id="u-1", tenant_id=TENANT, role=role, name_ar="م")
    with pytest.raises(HTTPException) as refused:
        await route.field_irrigation_recommendation(
            "fld_1", FieldIrrigationRequest(submit_to_decision=True, **body), user
        )
    return refused.value.status_code, refused.value.detail


@pytest.mark.parametrize("flag", [None, "", "0", "false", "maybe"])
async def test_switched_off_the_request_is_refused_by_name(monkeypatch, flag):
    monkeypatch.delenv(FLAG, raising=False)
    if flag is not None:
        monkeypatch.setenv(FLAG, flag)
    assert await ask(monkeypatch, automatic_execution=automatic()) == (
        409,
        "automatic_irrigation_run_disabled",
    )


async def test_the_same_permission_and_evidence_rules_as_a_manual_run(monkeypatch):
    monkeypatch.setenv(FLAG, "true")
    status, _ = await ask(monkeypatch, UserRole.VIEWER, automatic_execution=automatic())
    assert status == 403
    status, _ = await ask(monkeypatch, automatic_execution=automatic(), root_depth_m=1.0)
    assert status == 422
    assert await ask(monkeypatch, automatic_execution=automatic(), manual_execution=manual()) == (
        422,
        "manual_and_automatic_execution_together",
    )


@pytest.mark.parametrize("flag", ["0", "1"])
def test_a_request_that_does_not_name_a_run_declares_none(monkeypatch, flag):
    monkeypatch.setenv(FLAG, flag)
    assert FieldIrrigationRequest().execution_intent() is None
    request = FieldIrrigationRequest(manual_execution=manual())
    assert request.execution_intent() is request.manual_execution
