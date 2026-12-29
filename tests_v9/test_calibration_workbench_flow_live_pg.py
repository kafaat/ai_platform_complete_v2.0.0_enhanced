"""Calibration workbench over HTTP, with the platform's pool and a NOBYPASSRLS role."""

from __future__ import annotations

import json
from contextlib import asynccontextmanager
from datetime import UTC, datetime, timedelta
from uuid import uuid4

import pytest

from tests_v9.test_agronomic_settings_live_pg import ADMIN, APP, _office

pytestmark = [
    pytest.mark.integration,
    pytest.mark.slow,
    pytest.mark.skipif(not (ADMIN and APP), reason="requires the migrated calibration database"),
]
ADAPT = "/api/v1/calibration/ibb/adapt-from-evidence/apply"


@asynccontextmanager
async def flow(monkeypatch, *, effect="no_water_ledger", fault=None):
    # _office uses the same certified, restricted application role as farm settings.
    async with _office(monkeypatch) as office:
        from api.calibration import apply_region_override
        from api.calibration_ingest import evidence_digest

        office.act("owner", role="OWNER")
        admin = office.admin
        office.field = await admin.fetchval(
            "UPDATE fields SET crop='maize', gov='إب', lat=14, lon=44, elevation_m=100,"
            " irrigation_type=$3 WHERE tenant_id=$1::uuid AND farm_id=$2 RETURNING field_id",
            office.a,
            office.farm["north"],
            "rainfed" if effect == "rainfed_field" else "drip",
        )
        office.read_url = f"/api/v1/calibration/ibb/resolved?raw_field_id={office.field}"
        office.write_url = f"/api/v1/calibration/fields/{office.field}/irrigation-raw"
        now = datetime.now(UTC)
        try:
            await admin.execute(
                "INSERT INTO seasons (season_id,tenant_id,field_id,crops,sowing_date,status)"
                " VALUES ($1,$2::uuid,$3,$4::jsonb,current_date - 60,'active')",
                f"s-{office.field}",
                office.a,
                office.field,
                json.dumps(["maize"]),
            )
            if effect in ("next_ledger_run", None):
                await admin.execute(
                    "INSERT INTO water_ledger (tenant_id,field_id,ledger_date,depletion_mm,"
                    " taw_mm, raw_mm, created_by, decision, rain_source)"
                    " VALUES ($1::uuid,$2,current_date-1,12,$3,$4,'water-balance-auto',"
                    " 'auto:irrigation_unobserved','observed')",
                    office.a,
                    office.field,
                    100 if effect else None,
                    50 if effect else None,
                )
            draft = {"raw_fraction": 0.46}
            await admin.execute(
                "INSERT INTO calibration_override (tenant_id,region,override_values,source_ar,"
                " validated,created_by) VALUES ($1::uuid,'ibb',$2::jsonb,'trial',true,'expert')",
                office.a,
                json.dumps(draft),
            )
            until = (now + timedelta(days=-1 if fault == "expired" else 2)).isoformat()
            review = {
                "valid_until": until,
                "baseline_digest": evidence_digest(apply_region_override("ibb", draft)),
                "observation_refs": {"o": "original"},
                "cohort_digest": "a" * 64,
            }
            audit = (
                "INSERT INTO calibration_audit (tenant_id,region,action,new_values,actor)"
                " VALUES ($1::uuid,'ibb',$2,$3::jsonb,'expert') RETURNING audit_id"
            )
            office.review = str(
                await admin.fetchval(
                    audit,
                    office.a,
                    "stress_cohort_reviewed",
                    json.dumps(review),
                )
            )
            if fault in (None, "consumed"):
                receipt = {
                    "review_id": office.review,
                    "valid_until": until,
                    "decision_id": "d",
                    "cohort_digest": review["cohort_digest"],
                    "override_digest": evidence_digest(draft),
                }
                await admin.fetchval(audit, office.a, "stress_cohort_consumed", json.dumps(receipt))
            office.before = await audit_count(office)
            yield office
        finally:
            # Audit rows remain append-only in a distinct random tenant per case.
            for table in ("water_ledger", "seasons", "calibration_override"):
                await admin.execute(f"DELETE FROM {table} WHERE tenant_id=$1::uuid", office.a)


async def audit_count(office):
    return await office.admin.fetchval(
        "SELECT count(*) FROM calibration_audit WHERE tenant_id=$1::uuid", office.a
    )


async def read(office):
    response = await office.client.get(office.read_url)
    assert response.status_code == 200, response.text
    return response.json()


def activate(office, state):
    return {
        "action": "activate",
        "expected_scope": state["scope"],
        "expected_version": state["version"],
        "review_id": office.review,
        "valid_until": (datetime.now(UTC) + timedelta(hours=1)).isoformat(),
    }


def revoke(state):
    return {
        "action": "revoke",
        "evidence_ref": "report",
        "evidence_sha256": "b" * 64,
        "expected_scope": state["scope"],
        "expected_version": state["version"],
    }


@pytest.mark.parametrize("expected", ["next_ledger_run", None, "no_water_ledger", "rainfed_field"])
async def test_save_reload_revoke_and_reload(monkeypatch, expected):
    async with flow(monkeypatch, effect=expected) as w:
        result = await w.client.post(w.write_url, json=activate(w, await read(w)))
        assert result.status_code == 200, result.text
        current = await read(w)
        assert current["version"] == result.json()["version"]
        assert current["effect"] == result.json()["effect"]
        assert current["effect"]["reason"] == expected
        assert current["raw_fraction"] == 0.46
        data = revoke(current)
        response = await w.client.post(w.write_url, json=data)
        assert response.status_code == 200 and response.json()["effect"]["reason"] == "revoked"
        assert (await read(w))["version"] is None
        assert (await w.client.post(w.write_url, json=data)).status_code == 409
        assert await audit_count(w) == w.before + 2


async def test_updated_stage_requires_a_fresh_confirmation(monkeypatch):
    async with flow(monkeypatch) as w:
        state = await read(w)
        await w.admin.execute(
            "UPDATE seasons SET sowing_date=current_date - 2 WHERE field_id=$1", w.field
        )
        assert (await read(w))["scope"]["stage"] != state["scope"]["stage"]
        response = await w.client.post(w.write_url, json=activate(w, state))
        assert (
            response.status_code == 409 and response.json()["detail"] == "calibration_scope_changed"
        )
        assert await audit_count(w) == w.before


@pytest.mark.parametrize(
    "fault,reason",
    [
        ("expired", "stress_cohort_review_expired"),
        ("consumed", "stress_cohort_review_consumed"),
        ("changed", "stress_cohort_changed"),
    ],
)
async def test_apply_rechecks_the_review_before_writing(monkeypatch, fault, reason):
    async with flow(monkeypatch, fault=fault) as w:
        from api.routers import calibration

        async def changed_cohort(conn, tenant, region, refs):
            assert fault == "changed"
            assert (tenant, region, refs) == (w.a, "ibb", {"o": "original"})
            return {}, 1.0, "b" * 64

        # An independent agronomic calculation changes. The lock, review, baseline,
        # consumption check and final audit count all use the migrated database.
        monkeypatch.setattr(calibration, "read_stress_cohort", changed_cohort)
        response = await w.client.post(ADAPT, json={"confirm": True, "review_id": w.review})
        assert response.status_code == 409 and response.json()["detail"] == reason, response.text
        assert await audit_count(w) == w.before


async def test_read_and_write_do_not_leave_the_granted_farm(monkeypatch):
    async with flow(monkeypatch) as w:
        data = activate(w, await read(w))
        await w.admin.execute(
            "INSERT INTO farm_access_grants(tenant_id,user_id,farm_id,granted_by)"
            " VALUES($1::uuid,'outside',$2,'test')",
            w.a,
            w.farm["south"],
        )
        w.act("outside")
        assert (await w.client.get(w.read_url)).status_code == 404
        assert (await w.client.post(w.write_url, json=data)).status_code == 404
        assert await audit_count(w) == w.before


async def test_manager_can_read_granted_scope_but_not_another_region(monkeypatch):
    async with flow(monkeypatch) as w:
        w.act("first")
        assert (await read(w))["scope"]["field_id"] == w.field
        mismatch = await w.client.get(w.read_url.replace("/ibb/", "/jawf/"))
        assert (
            mismatch.status_code == 409
            and mismatch.json()["detail"] == "review_field_region_mismatch"
        )


async def test_an_existing_activation_cannot_be_revoked_with_a_stale_version(monkeypatch):
    async with flow(monkeypatch) as w:
        state = await read(w)
        assert (await w.client.post(w.write_url, json=activate(w, state))).status_code == 200
        response = await w.client.post(w.write_url, json=revoke({**state, "version": "older"}))
        assert (
            response.status_code == 409
            and response.json()["detail"] == "calibration_activation_changed"
        )
        assert await audit_count(w) == w.before + 1
