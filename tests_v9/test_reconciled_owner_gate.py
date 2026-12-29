"""Only the overlap between the current field guard and draft #2116."""

import asyncio
from datetime import UTC, datetime, timedelta
from unittest.mock import AsyncMock

import pytest

pytestmark = pytest.mark.unit


@pytest.mark.parametrize(
    "material,dependency,expected",
    [
        ("changed", "kept", "field"),
        ("kept", "changed", "receipt_dependencies_changed"),
        ("kept", None, "receipt_dependencies_changed"),
        ("kept", "kept", None),
    ],
)
def test_current_guard_and_r36_coexist(monkeypatch, material, dependency, expected):
    from api import decision_service_client as client
    from api import lab_store, persisted_canonical_repositories

    from shared.ai.advice_audit_receipt import FIELD_CHANGED

    monkeypatch.setenv("ADVICE_RECEIPT_MAX_AGE_SECONDS", "r3.6")
    monkeypatch.setattr(
        persisted_canonical_repositories, "field_material_digest", AsyncMock(return_value="kept")
    )
    monkeypatch.setattr(lab_store, "advice_field_dependencies", AsyncMock(return_value="kept"))
    conn = AsyncMock()
    conn.fetchrow.return_value = {
        "field_id": "f",
        "field_digest": material,
        "advice_dependencies": dependency,
    }
    question = {"field_id": "f", "receipt_id": "r", "operations": []}
    actual = asyncio.run(client.asked_advice_refusal(conn, question, "tenant"))
    assert actual == (FIELD_CHANGED if expected == "field" else expected)
    assert " AS advice_dependencies" in client.ADVICE_RECEIPT_SQL
    assert " AS field_digest" in client.ADVICE_RECEIPT_SQL


def test_current_soil_limit_does_not_inherit_draft_general_window(monkeypatch):
    from shared.ai.advice_audit_receipt import _age_limit, _age_limits
    from shared.ai.advice_farm_age import farm_age_end

    monkeypatch.setenv("ADVICE_RECEIPT_MAX_AGE_SECONDS", "r3.6")
    assert _age_limit(_age_limits(), {"operation_type": "soil_execution"}) == 48 * 3600
    issued = datetime(2026, 1, 1, tzinfo=UTC)
    end = farm_age_end({"soil": 3}, [{"operation_type": "soil_execution"}], issued)
    assert end == issued + timedelta(hours=3)
