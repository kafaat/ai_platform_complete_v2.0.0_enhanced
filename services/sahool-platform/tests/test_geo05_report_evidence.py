"""Integrity checks for the authenticated report projections and their source signals."""

import hashlib
import json
import os
from datetime import date
from types import SimpleNamespace
from unittest.mock import AsyncMock
from uuid import UUID

import pytest
import pytest_asyncio
from api.reports import with_report_evidence
from api.routers import reports
from fastapi import HTTPException


def test_reproducible_projection_scoped_to_kind_and_tenant():
    field = UUID(int=7)
    body = {"field_id": field, "name": "القطاع", "areas": {"B": 2, "A": 1}}
    args = {"kind": "field_summary", "tenant_id": "t1"}
    manifest = with_report_evidence(body, **args)["evidence_manifest"]
    canonical = json.dumps(
        {
            **args,
            "version": "sahool.report-evidence/v1",
            "report": {**body, "field_id": str(field)},
        },
        sort_keys=True,
        separators=(",", ":"),
        ensure_ascii=False,
    )
    assert hashlib.sha256(canonical.encode()).hexdigest() == manifest["report_sha256"]
    assert manifest["inputs_sha256"] is manifest["asset_sha256"] is None
    assert "summary_projection_only" in manifest["limitations"]
    reordered = {"areas": {"A": 1, "B": 2}, "name": "القطاع", "field_id": str(field)}
    assert with_report_evidence(reordered, **args)["evidence_manifest"] == manifest
    for report, options in [
        ({**body, "field_id": "other"}, args),
        (body, {**args, "kind": "season_summary"}),
        (body, {**args, "tenant_id": "t2"}),
    ]:
        other = with_report_evidence(report, **options)["evidence_manifest"]
        assert other["report_sha256"] != manifest["report_sha256"]


def test_nonfinite_reading_cannot_get_an_input_digest():
    response = with_report_evidence(
        {"field_id": "f"},
        tenant_id="t",
        kind="field_sustainability",
        source_inputs={"ph": float("nan")},
    )
    manifest = response["evidence_manifest"]
    assert manifest["inputs_sha256"] is None
    assert "inputs_not_canonicalizable" in manifest["limitations"]


def test_private_references_are_bound_but_not_exported():
    report = {"score": 70}

    def project(ref):
        return with_report_evidence(
            report, tenant_id="t", kind="field_sustainability", source_inputs={"result_ids": [ref]}
        )

    left, right = project("secret-ref"), project("changed")
    assert "secret-ref" not in json.dumps(left)
    assert left["evidence_manifest"]["report_sha256"] == right["evidence_manifest"]["report_sha256"]
    assert left["evidence_manifest"]["inputs_sha256"] != right["evidence_manifest"]["inputs_sha256"]


@pytest_asyncio.fixture
async def report_user(monkeypatch):
    """Run the real tenant_connection on a single isolated PostgreSQL session."""
    import asyncpg
    from api import platform_runtime

    url = os.getenv("TEST_DATABASE_URL")
    if not url:
        pytest.skip("requires a restricted TEST_DATABASE_URL")
    async with asyncpg.create_pool(url, min_size=1, max_size=1) as pool:
        async with pool.acquire() as conn:
            assert not await conn.fetchval(
                "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname=current_user"
            )
            await conn.execute("""
                CREATE TEMP TABLE fields(field_id text, tenant_id text, name text,
                    area_ha numeric, crop text, soil_type text);
                INSERT INTO fields(field_id,tenant_id) VALUES('f1','t1'),('hidden','t2');
                ALTER TABLE pg_temp.fields ENABLE ROW LEVEL SECURITY;
                ALTER TABLE pg_temp.fields FORCE ROW LEVEL SECURITY;
                CREATE POLICY geo05 ON pg_temp.fields
                  USING (tenant_id=current_setting('app.current_tenant',true));
            """)
        monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
        yield SimpleNamespace(tenant_id="t1", user_id="reader", role="viewer")


@pytest.mark.asyncio
async def test_sustainability_binds_input_changes_even_when_score_does_not_change(
    monkeypatch, report_user
):
    from api import field_state_projection, lab_store

    state = {"soil_lab": {"ec_evidence_ref": "separate-ec-reference"}}
    soil = {
        "source": "soil_lab_results",
        "sampled_on": date(2026, 8, 1),
        "evidence_ref": "lab_samples:s1",
        "legacy_result": None,
        "values": {"ph": 6.1},
        "result_ids": {"ph": "internal-result-id"},
    }
    monkeypatch.setattr(
        field_state_projection, "recompute_field_state", AsyncMock(return_value={"state": state})
    )
    monkeypatch.setattr(lab_store, "latest_approved_soil_analysis", AsyncMock(return_value=soil))

    async def read():
        return await reports.field_sustainability("f1", report_user)

    first = await read()
    assert first["soil_lab_evidence_ref"] == "lab_samples:s1"
    assert "internal-result-id" not in json.dumps(first)
    assert "separate-ec-reference" not in json.dumps(first)
    before = first["evidence_manifest"]
    assert len(before["inputs_sha256"]) == 64
    soil["values"]["ph"] = 6.4
    second = await read()
    assert first["sustainability"]["overall_score"] == second["sustainability"]["overall_score"]
    after = second["evidence_manifest"]
    assert before["report_sha256"] != after["report_sha256"]
    assert before["inputs_sha256"] != after["inputs_sha256"]
    state["soil_lab"]["ec_evidence_ref"] = "changed"
    third = (await read())["evidence_manifest"]
    assert third["report_sha256"] == after["report_sha256"]
    assert third["inputs_sha256"] != after["inputs_sha256"]


@pytest.mark.asyncio
async def test_hidden_field_still_gives_404_without_evidence(report_user):
    with pytest.raises(HTTPException) as exc:
        await reports.report_field_summary("hidden", report_user)
    assert exc.value.status_code == 404
