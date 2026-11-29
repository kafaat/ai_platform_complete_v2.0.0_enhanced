"""Inspection -> maintenance work order contract without a database (Madar #321, v294).

The live journey is certified in tests_v9/test_inspection_work_order_live_pg.py. These pin the
pieces that do not need PostgreSQL: the request shape, the named 409s for the v294 refusals, and
the explicit refusal on a store that has not applied v294 (no work order without its link).
"""

from __future__ import annotations

import asyncio
import uuid

import api.main  # noqa: F401 - the app first: api.main includes the router at its end
import pytest
from api.equipment_models import MaintenanceRequest
from api.routers.equipment import existing_inspection_work_order, inspection_refusal
from fastapi import HTTPException
from pydantic import ValidationError

pytestmark = pytest.mark.unit

REF = {
    "field_id": "f-1",
    "task_id": str(uuid.uuid4()),
    "evidence_version": 1,
    "evidence_digest": "a" * 64,
}


def test_an_inspection_work_order_opens_planned_without_a_performed_date():
    req = MaintenanceRequest(kind="repair", inspection=REF)
    assert req.inspection is not None and req.inspection.evidence_version == 1
    for change in ({"status": "done"}, {"status": "cancelled"}, {"performed_date": "2026-11-01"}):
        with pytest.raises(ValidationError):
            MaintenanceRequest(kind="repair", inspection=REF, **change)
    # Without an inspection reference the legacy record shapes stay accepted.
    assert MaintenanceRequest(kind="repair", status="done", performed_date="2026-11-01")


@pytest.mark.parametrize(
    "field,value",
    [("evidence_digest", "A" * 64), ("evidence_digest", "a" * 63), ("evidence_version", 0)],
)
def test_the_inspection_reference_is_validated(field, value):
    with pytest.raises(ValidationError):
        MaintenanceRequest(kind="repair", inspection=REF | {field: value})


class _Refused(Exception):
    def __init__(self, sqlstate):
        super().__init__(sqlstate)
        self.sqlstate = sqlstate


@pytest.mark.parametrize(
    "sqlstate,error",
    [
        ("SH009", "inspection_approval_required"),
        ("SH010", "inspection_approval_revoked"),
        ("SH011", "inspection_version_superseded"),
        ("SH012", "inspection_work_order_reference_mismatch"),
        ("23505", "inspection_work_order_conflict"),
    ],
)
def test_v294_refusals_are_named_conflicts(sqlstate, error):
    named = inspection_refusal(_Refused(sqlstate))
    assert isinstance(named, HTTPException)
    assert (named.status_code, named.detail["error"]) == (409, error)


def test_other_database_errors_are_not_translated():
    assert inspection_refusal(_Refused("08006")) is None
    assert inspection_refusal(RuntimeError("boom")) is None


class _PreV294Conn:
    def __init__(self):
        self.calls = []

    async def fetchval(self, sql, *args):
        self.calls.append(sql)
        return None  # to_regclass: the link table does not exist

    async def execute(self, sql, *args):  # pragma: no cover - must not be reached
        raise AssertionError("no lock or write before v294")


def test_a_store_without_v294_refuses_instead_of_writing_an_unlinked_work_order():
    conn = _PreV294Conn()
    req = MaintenanceRequest(kind="repair", inspection=REF)
    with pytest.raises(HTTPException) as refused:
        asyncio.run(
            existing_inspection_work_order(conn, str(uuid.uuid4()), "eqp-1", req.inspection)
        )
    assert refused.value.status_code == 409
    assert refused.value.detail["error"] == "inspection_work_order_unavailable"
    assert conn.calls == ["SELECT to_regclass($1)"]
