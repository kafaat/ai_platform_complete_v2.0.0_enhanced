"""SM-03 live: build a candidate, approve it, and read the approved row as the water balance does.

Runs the soil service's real routes on a migrated PostgreSQL as the restricted NOBYPASSRLS role
(``TEST_DATABASE_URL``), through the service's own lifespan pool (``asyncpg.create_pool`` and its
RLS role check); field ownership is stubbed (its own tests cover it).
"""

from __future__ import annotations

import asyncio
import os
import sys
import uuid
from pathlib import Path

import main
import pytest
from fastapi.testclient import TestClient

pytestmark = [pytest.mark.integration]
asyncpg = pytest.importorskip("asyncpg")
APP_DSN = os.getenv("TEST_DATABASE_URL") or ""
# F6: under the soil owner certification a missing database is a failure, as in conftest.py.
if not APP_DSN and os.getenv("SOIL_OWNER_CERTIFICATION_REQUIRED", "0") == "1":
    pytest.fail("soil owner certification requires TEST_DATABASE_URL", pytrace=False)
pytestmark.append(pytest.mark.skipif(not APP_DSN, reason="declared skip (not a pass): no database"))
TOKEN = "synthetic-sensor-calibration"
SAMPLES = [
    {"probe_value": 20, "gravimetric_g_g": 0.10, "bulk_density_g_cm3": 1.4},
    {"probe_value": 40, "gravimetric_g_g": 0.15, "bulk_density_g_cm3": 1.4},
    {"probe_value": 60, "gravimetric_g_g": 0.20, "bulk_density_g_cm3": 1.4},
]


def test_a_candidate_is_built_approved_as_a_new_row_and_read_by_the_water_balance(monkeypatch):
    tenant, field = str(uuid.uuid4()), f"f-{uuid.uuid4().hex[:10]}"

    async def owner(_field_id):
        return tenant

    monkeypatch.setattr(main, "AGENT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "DATABASE_URL", APP_DSN)  # the lifespan opens the real pool
    monkeypatch.setenv("SOIL_PROJECTION_WORKER_ENABLED", "false")
    monkeypatch.setattr(main, "_field_owner", owner)
    headers = {"X-Agent-Token": TOKEN, "X-Tenant-Id": tenant}
    with TestClient(main.app) as client:
        built = client.post(
            f"/v1/soil/fields/{field}/sensor-calibrations",
            json={
                "source_id": "probe-7",
                "depth_from_cm": 10,
                "depth_to_cm": 30,
                "samples": SAMPLES,
                "built_by": "technician-3",
            },
            headers=headers,
        )
        assert built.status_code == 201, built.text
        cand = built.json()
        assert cand["status"] == "candidate" and cand["slope"] == pytest.approx(0.35)
        # F5: samples that are not objects are refused with a reason, not a server error.
        bad = client.post(
            f"/v1/soil/fields/{field}/sensor-calibrations",
            json={
                "source_id": "probe-7",
                "depth_from_cm": 10,
                "depth_to_cm": 30,
                "samples": [1, 2, 3],
                "built_by": "technician-3",
            },
            headers=headers,
        )
        assert bad.status_code == 422 and "sample_invalid" in bad.text
        window = {
            "valid_from": "2026-12-01T00:00:00+03:00",
            "valid_until": "2027-03-01T00:00:00+03:00",
        }
        approve = f"/v1/soil/fields/{field}/sensor-calibrations/{cand['calibration_id']}/approve"
        # F4: the builder cannot approve their own candidate (declared names; see the router).
        own = client.post(approve, json={"approved_by": "technician-3", **window}, headers=headers)
        assert own.status_code == 422 and "approver_is_builder" in own.text
        approved = client.post(
            f"/v1/soil/fields/{field}/sensor-calibrations/{cand['calibration_id']}/approve",
            json={
                "approved_by": "agronomist-1",
                "valid_from": "2026-12-01T00:00:00+03:00",
                "valid_until": "2027-03-01T00:00:00+03:00",
            },
            headers=headers,
        )
        assert approved.status_code == 201, approved.text
        # F3: a candidate is approved once; a second approval is refused, not a second row.
        twice = client.post(
            approve, json={"approved_by": "agronomist-2", **window}, headers=headers
        )
        assert twice.status_code == 409 and "candidate_already_approved" in twice.text
        # Already approved is the answer even when the new window would itself be refused.
        late = client.post(
            approve,
            json={
                "approved_by": "agronomist-2",
                "valid_from": "2027-12-01T00:00:00+03:00",
                "valid_until": "2029-01-01T00:00:00+03:00",
            },
            headers=headers,
        )
        assert late.status_code == 409 and "candidate_already_approved" in late.text
        again = client.post(
            f"/v1/soil/fields/{field}/sensor-calibrations/{approved.json()['calibration_id']}/approve",
            json={
                "approved_by": "x",
                "valid_from": "2026-12-01T00:00:00+03:00",
                "valid_until": "2027-01-01T00:00:00+03:00",
            },
            headers=headers,
        )
        assert again.status_code == 422 and "only_a_candidate" in again.text

    async def read_back():
        conn = await asyncpg.connect(APP_DSN)
        try:
            async with conn.transaction():
                await conn.execute("SELECT set_config('app.current_tenant', $1, true)", tenant)
                rows = await conn.fetch(
                    "SELECT status FROM soil_regional_calibrations WHERE tenant_id=$1 AND field_id=$2"
                    " ORDER BY status",
                    tenant,
                    field,
                )
                platform = Path(__file__).resolve().parents[2] / "sahool-platform"
                sys.path.insert(0, str(platform))
                from api.water_ledger_inputs import PRODUCT_TYPE, SENSOR_CALIBRATIONS_SQL

                seen = await conn.fetch(SENSOR_CALIBRATIONS_SQL, tenant, field, PRODUCT_TYPE)
                return [r["status"] for r in rows], sorted(r["status"] for r in seen)
        finally:
            await conn.close()

    rows, seen = asyncio.run(read_back())
    assert rows == ["approved", "candidate"]  # the candidate stays; approval is a new row
    assert seen == [
        "approved",
        "candidate",
    ]  # the water balance reads both and applies only approved


def test_two_concurrent_approvals_write_one_row_and_one_is_refused(monkeypatch):
    """N1: both requests pass the early check; the insert itself lets only the first write.

    Five candidates, each approved twice at once through the app (real pool, restricted role):
    every time exactly one 201 and one 409, and the stored row is the winner's.
    """
    import httpx

    tenant = str(uuid.uuid4())

    async def owner(_field_id):
        return tenant

    monkeypatch.setattr(main, "AGENT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "_field_owner", owner)
    headers = {"X-Agent-Token": TOKEN, "X-Tenant-Id": tenant}

    async def run():
        pool = await asyncpg.create_pool(APP_DSN, min_size=2, max_size=6, statement_cache_size=0)
        monkeypatch.setattr(main, "_pool", pool)
        outcomes = []
        try:
            transport = httpx.ASGITransport(app=main.app)
            async with httpx.AsyncClient(transport=transport, base_url="http://soil") as client:
                for _ in range(5):
                    field = f"f-{uuid.uuid4().hex[:10]}"
                    built = await client.post(
                        f"/v1/soil/fields/{field}/sensor-calibrations",
                        json={
                            "source_id": "probe-7",
                            "depth_from_cm": 10,
                            "depth_to_cm": 30,
                            "samples": SAMPLES,
                            "built_by": "technician-3",
                        },
                        headers=headers,
                    )
                    assert built.status_code == 201, built.text
                    approve = (
                        f"/v1/soil/fields/{field}/sensor-calibrations/"
                        f"{built.json()['calibration_id']}/approve"
                    )
                    replies = await asyncio.gather(
                        *(
                            client.post(
                                approve,
                                json={
                                    "approved_by": who,
                                    "valid_from": "2026-12-01T00:00:00+03:00",
                                    "valid_until": until,
                                },
                                headers=headers,
                            )
                            for who, until in (
                                ("agronomist-A", "2027-03-01T00:00:00+03:00"),
                                ("agronomist-B", "2027-02-01T00:00:00+03:00"),
                            )
                        )
                    )
                    async with pool.acquire() as conn, conn.transaction():
                        await conn.execute(
                            "SELECT set_config('app.current_tenant', $1, true)", tenant
                        )
                        stored = await conn.fetch(
                            "SELECT payload->>'approved_by' AS who FROM soil_regional_calibrations"
                            " WHERE tenant_id=$1 AND field_id=$2 AND status='approved'",
                            tenant,
                            field,
                        )
                    outcomes.append((replies, [r["who"] for r in stored]))
        finally:
            await pool.close()
        return outcomes

    for replies, stored in asyncio.run(run()):
        codes = sorted(r.status_code for r in replies)
        assert codes == [201, 409], [r.text for r in replies]
        loser = next(r for r in replies if r.status_code == 409)
        assert "candidate_already_approved" in loser.text
        winner = next(r for r in replies if r.status_code == 201)
        assert stored == [winner.json()["approved_by"]]  # one row, and it is the winner's


# ── ADR-0053: the builder and the approver are the signed people, never names in the body ──────
JWT_KEY = uuid.uuid4().hex * 2


def _bearer(user: str, tenant: str, **changes) -> dict:
    import time

    import jwt

    now = int(time.time())
    claims = {
        "sub": user,
        "role": "agronomist",
        "tenant_id": tenant,
        "jti": uuid.uuid4().hex,
        "iss": "sahool-auth",
        "aud": "sahool",
        "iat": now,
        "nbf": now,
        "exp": now + 600,
        **changes,
    }
    return {"Authorization": "Bearer " + jwt.encode(claims, JWT_KEY, algorithm="HS256")}


@pytest.fixture
def signed_soil(monkeypatch):
    tenant = str(uuid.uuid4())

    async def owner(_field_id):
        return tenant

    monkeypatch.setattr(main, "AGENT_TOKEN", TOKEN)
    monkeypatch.setattr(main, "DATABASE_URL", APP_DSN)
    monkeypatch.setenv("SOIL_PROJECTION_WORKER_ENABLED", "false")
    monkeypatch.setenv("SOIL_REQUIRE_SIGNED_APPROVER", "true")
    monkeypatch.setenv("JWT_SECRET", JWT_KEY)
    monkeypatch.delenv("JWT_PUBLIC_KEY", raising=False)
    monkeypatch.delenv("SAHOOL_SPECIALTY_ENFORCE", raising=False)
    monkeypatch.setattr(main, "_field_owner", owner)
    field = f"f-{uuid.uuid4().hex[:10]}"
    base = f"/v1/soil/fields/{field}/sensor-calibrations"
    with TestClient(main.app) as client:

        def post(path, body, person=None, person_tenant=None, **claims):
            headers = {"X-Agent-Token": TOKEN, "X-Tenant-Id": tenant}
            if person:
                headers |= _bearer(person, person_tenant or tenant, **claims)
            return client.post(base + path, json=body, headers=headers)

        yield post


BUILD = {"source_id": "probe-7", "depth_from_cm": 10, "depth_to_cm": 30, "samples": SAMPLES}
WINDOW = {"valid_from": "2026-12-01T00:00:00+03:00", "valid_until": "2027-03-01T00:00:00+03:00"}


def test_the_signed_people_build_and_approve_and_the_body_cannot_name_another(signed_soil):
    post = signed_soil
    assert post("", {**BUILD, "built_by": "technician-3"}).status_code == 401
    lied = post("", {**BUILD, "built_by": "someone-else"}, "tech-1")
    assert (lied.status_code, lied.json()["detail"]) == (403, "approver_identity_mismatch")
    built = post("", BUILD, "tech-1")
    assert built.status_code == 201, built.text
    assert built.json()["built_by"] == "tech-1"
    assert built.json()["builder_identity"] == "signed_access_token"
    approve = f"/{built.json()['calibration_id']}/approve"

    refusals = {
        "no signed person": (post(approve, {**WINDOW, "approved_by": "agro-1"}), 401),
        "a name in the body that is not the signed one": (
            post(approve, {**WINDOW, "approved_by": "agro-1"}, "tech-1"),
            403,
        ),
        "the builder": (post(approve, WINDOW, "TECH-1 "), 422),
        "another tenant's token": (post(approve, WINDOW, "agro-1", str(uuid.uuid4())), 403),
        "an expired token": (post(approve, WINDOW, "agro-1", exp=1), 401),
    }
    assert {why: r.status_code for why, (r, _) in refusals.items()} == {
        why: code for why, (_, code) in refusals.items()
    }
    # None of them consumed the candidate: the independent signed approver still can.
    done = post(approve, WINDOW, "agro-1")
    assert done.status_code == 201, done.text
    assert done.json()["approved_by"] == "agro-1"
    assert done.json()["approver_identity"] == "signed_access_token"


def test_a_candidate_whose_builder_was_only_declared_is_not_approved_by_a_signed_person(
    signed_soil, monkeypatch
):
    monkeypatch.setenv("SOIL_REQUIRE_SIGNED_APPROVER", "false")  # development
    built = signed_soil("", {**BUILD, "built_by": "technician-3"})
    assert built.status_code == 201 and built.json()["builder_identity"] == "declared_unverified"
    refused = signed_soil(f"/{built.json()['calibration_id']}/approve", WINDOW, "agro-1")
    assert refused.status_code == 422 and "candidate_builder_unverified" in refused.text


def test_production_needs_a_signed_person_whatever_the_switch_says(signed_soil, monkeypatch):
    monkeypatch.setenv("SOIL_REQUIRE_SIGNED_APPROVER", "false")
    monkeypatch.setenv("SAHOOL_ENV", "production")
    assert signed_soil("", {**BUILD, "built_by": "technician-3"}).status_code == 401


def test_enforced_specialties_refuse_the_approval_this_service_cannot_prove(
    signed_soil, monkeypatch
):
    built = signed_soil("", BUILD, "tech-1").json()
    monkeypatch.setenv("SAHOOL_SPECIALTY_ENFORCE", "1")
    refused = signed_soil(f"/{built['calibration_id']}/approve", WINDOW, "agro-1")
    assert refused.status_code == 403
    assert refused.json()["detail"] == {"error": "specialty_not_loaded", "specialty": "soil"}
