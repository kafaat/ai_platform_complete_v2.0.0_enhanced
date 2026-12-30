"""Verify every valid runtime expansion without executing user-provided SQL."""

import ast
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest
from api import field_models, harvest_models

from scripts.ci.owner_call_contract import source, verify
from scripts.staging.writer_cutover import records
from shared.owner_calls import owner_db, routine

pytestmark = pytest.mark.unit


@pytest.mark.asyncio
async def test_all_four_variable_lock_plans_match_deployed_catalog(monkeypatch):
    assert verify() == 122
    ops = records()
    locks = set()
    monkeypatch.setattr(harvest_models, "require_server_farm_scope", AsyncMock())
    monkeypatch.setenv("SAHOOL_OWNER_CALLS", "required")
    conn = AsyncMock()
    for restricted, enforced in ((False, False), (True, False), (True, True)):
        monkeypatch.setattr(
            harvest_models,
            "farm_restriction",
            lambda *_, restricted=restricted: {"sample"} if restricted else None,
        )
        monkeypatch.setattr(
            harvest_models, "enforcement_requested", lambda enforced=enforced: enforced
        )
        await harvest_models.check_lot_write(
            conn, SimpleNamespace(farm_access_all=True), lot_id="lot1"
        )
        invocation = conn.fetchval.await_args.args[0]
        locks.add(invocation.split("sahool_owner_calls.")[1].split("(")[0])
    tree = source("services/sahool-platform/api/routers/fields.py")
    (expr,) = (
        n
        for n in ast.walk(tree)
        if isinstance(n, ast.JoinedStr)
        and "_FIELD_DETAIL_SELECT" in ast.unparse(n)
        and "FOR UPDATE" in ast.unparse(n)
    )
    sql = "".join(
        n.value if isinstance(n, ast.Constant) else field_models._FIELD_DETAIL_SELECT
        for n in expr.values
    )
    locks.add(routine(sql))
    assert len(locks) == 4 and locks <= ops.keys()
    assert all(ops[k]["table"] == "fields" for k in locks)


@pytest.mark.asyncio
async def test_denied_procedure_never_retries_table_write(monkeypatch):
    monkeypatch.setenv("SAHOOL_OWNER_CALLS", "required")
    conn = AsyncMock()
    conn.fetchval.side_effect = PermissionError("procedure denied")
    with pytest.raises(PermissionError):
        await owner_db(conn).execute("sample", 88)
    conn.execute.assert_not_called()
    assert conn.fetchval.await_count == 1
    monkeypatch.setenv("SAHOOL_OWNER_CALLS", "typo")
    with pytest.raises(RuntimeError):
        owner_db(conn)


def test_legacy_platform_reprovision_keeps_every_revocation():
    from scripts.staging.writer_cutover import ROOT, targets

    helper = (ROOT / "migrations/helpers/provision_platform_roles.psql").read_text(encoding="utf-8")
    block = helper.split("DO $owner_calls$")[1].split("$owner_calls$;")[0]
    assert "FROM sahool_platform, sahool_platform_jobs;" in block
    for table in targets(records(), "sahool-platform"):
        assert "public." + table in block
