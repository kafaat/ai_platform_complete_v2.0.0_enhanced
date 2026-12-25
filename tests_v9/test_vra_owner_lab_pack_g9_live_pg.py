"""G9 (F-E10) — the VRA prescription reads the owner's approved soil lab result, on live PG.

``generate_vra_prescription`` accepts approved lab evidence only from the server-built
``evidence_context["approved_soil_lab"]`` block (W0-12). The advisor feeds the engine the
platform's AI context pack, so the pack has to carry that block, read from the lab owner
(sahool-platform, ``soil_lab_results``) through the same read the field 4R plan uses
(``lab_store._advisor_soil_rows``). Over a migrated Postgres, through a NOBYPASSRLS role:

- an approved sample reaches the prescription with each result's method, unit, sampling
  date, depth and approval reference, and the zones are lab supported by its
  fertilizer-relevant result (F-SN-01: the pH is listed as not eligible, not used);
- a newer sample that is not approved is not used;
- another tenant's approved sample on the same field is not used;
- a field with no approved lab result says the prescription was computed without
  laboratory data;
- the prescription stays not machine-exportable and review-required either way.
"""

from __future__ import annotations

import asyncio
import json
import os
import sys
import uuid
from datetime import UTC, date, datetime, timedelta
from pathlib import Path
from types import SimpleNamespace
from unittest.mock import AsyncMock

import pytest

pytestmark = [pytest.mark.integration]

asyncpg = pytest.importorskip("asyncpg")
pytest.importorskip("fastapi")

ROOT = Path(__file__).resolve().parents[1]
PLATFORM = ROOT / "services" / "sahool-platform"
DSN = os.getenv(
    "TEST_DATABASE_URL",
    "postgresql://sahool_test:test_password@127.0.0.1:5433/sahool_test",
)
ADMIN_DSN = os.getenv("TEST_DATABASE_ADMIN_URL", DSN)
_TABLES = ("lab_samples", "soil_lab_results", "fields")


async def _probe() -> str:
    try:
        conn = await asyncpg.connect(ADMIN_DSN, timeout=5)
    except Exception as exc:  # noqa: BLE001 - any failure means "no database here"
        return f"{type(exc).__name__}: {exc}"
    try:
        for table in _TABLES:
            if await conn.fetchval("SELECT to_regclass($1)", f"public.{table}") is None:
                return f"schema not migrated ({table} missing)"
    finally:
        await conn.close()
    return ""


_WHY = asyncio.run(_probe())
pytestmark.append(pytest.mark.skipif(bool(_WHY), reason=f"declared skip (not a pass): {_WHY}"))

_ZONES = [
    {"zone_id": "pz-1", "productivity_class": "high", "area_ha": 4.0},
    {"zone_id": "pz-2", "productivity_class": "medium", "area_ha": 4.0},
    {"zone_id": "pz-3", "productivity_class": "low", "area_ha": 4.0},
]


# Fertilizer VRA needs an explicit rate basis (no invented default rate); these tests measure
# lab eligibility, so they declare a product basis at the former default of 120 kg/ha.
_BASIS = {
    "rate_basis": "product",
    "base_rate": 120,
    "product_ref": "TSP 0-46-0",
    "nutrient": "P2O5",
    "product_grade_pct": 46,
}


def _platform():
    if str(PLATFORM) not in sys.path:
        sys.path.insert(0, str(PLATFORM))
    if str(ROOT) not in sys.path:
        sys.path.insert(0, str(ROOT))
    import api.main as main

    return main


async def _seed_sample(admin, *, tenant, field, status, sampled_on, results):
    sid = f"g9-{uuid.uuid4().hex[:12]}"
    await admin.execute(
        """INSERT INTO lab_samples (sample_id, tenant_id, field_id, kind, latitude, longitude,
                                    sampled_on, depth_cm_from, depth_cm_to, status, created_by)
           VALUES ($1, $2::uuid, $3, 'soil', 15.3, 44.2, $4, 0, 30, $5, 'seed')""",
        sid,
        tenant,
        field,
        sampled_on,
        status,
    )
    ids = {}
    for analyte, value, unit, method, quality in results:
        rid = str(uuid.uuid4())
        approved_at = datetime.now(UTC) - timedelta(days=1) if quality == "approved" else None
        await admin.execute(
            """INSERT INTO soil_lab_results (result_id, tenant_id, sample_id, analyte, value_json,
                                             unit, method_code, quality_status, observed_at,
                                             approved_by, approved_at)
               VALUES ($1::uuid, $2::uuid, $3, $4, $5::jsonb, $6, $7, $8, $9, $10, $11)""",
            rid,
            tenant,
            sid,
            analyte,
            json.dumps(value),
            unit,
            method,
            quality,
            datetime.now(UTC) - timedelta(days=2),
            "reviewer-1" if approved_at else None,
            approved_at,
        )
        ids[analyte] = rid
    return sid, ids


async def _check_wire_context(monkeypatch, user, field):
    from api.routers import field_ai_context as target  # noqa: PLC0415
    from fastapi import FastAPI  # noqa: PLC0415
    from httpx import ASGITransport, AsyncClient  # noqa: PLC0415

    from tests_v9.test_field_ai_context_compaction import _imagery  # noqa: PLC0415

    app = FastAPI()
    app.include_router(target.router)
    route = next(
        route
        for route in app.routes
        if getattr(route, "endpoint", None) is target.field_ai_context_pack
    )
    app.dependency_overrides[route.dependant.dependencies[0].call] = lambda: user
    imagery = _imagery(20, "truecolor", "ndvi", "ndmi", "ndre", "reci", "msavi")
    envelope = {"tenant_id": str(user.tenant_id), "enabled": False, "padding": ""}
    with monkeypatch.context() as mp:
        mp.setattr(target, "_optional_imagery_timeline", AsyncMock(return_value=(imagery, None)))
        mp.setattr(target, "build_ai_policy_envelope", lambda *_: envelope.copy())
        async with AsyncClient(transport=ASGITransport(app=app), base_url="http://test") as client:
            url = f"/api/v1/fields/{field}/ai-context-pack"
            params = {"include_weather": "false", "include_events": "false"}
            response = await client.get(url, params=params)
            assert response.status_code == 200
            envelope["padding"] = "x" * (35_800 - len(response.content))
            response = await client.get(url, params=params)
            assert response.status_code == 200
            document = response.json()
            budget = document["readiness"]["context_budget"]
            assert 35_750 < len(response.content) <= 36_000
            assert budget["actual_bytes_after_final_trim"] == len(response.content)
            assert not budget["trimmed"]
            assert len(document["imagery_timeline"]["per_indicator"]["truecolor"]["dates"]) == 20
            envelope["padding"] = "x" * 40_000
            assert (await client.get(url, params=params)).status_code == 413


async def _scenario(
    monkeypatch, *, check_wire: bool = False, approved_sample_status: str = "approved"
) -> dict:
    main = _platform()
    from api.routers.field_ai_context import field_ai_context_pack
    from core.canonical_schemas import UserRole, UserSchema

    from services.ai_agronomist import ai_evidence_runtime as runtime

    tenant, other = str(uuid.uuid4()), str(uuid.uuid4())
    tag = uuid.uuid4().hex[:8]
    lab_field, bare_field = f"g9-lab-{tag}", f"g9-bare-{tag}"
    admin = await asyncpg.connect(ADMIN_DSN)
    role = None
    if (
        await admin.fetchval(
            "SELECT rolsuper OR rolbypassrls FROM pg_roles WHERE rolname = current_user"
        )
        and DSN == ADMIN_DSN
    ):
        role = f"g9_rls_{uuid.uuid4().hex[:10]}"
        await admin.execute(
            f'CREATE ROLE "{role}" NOLOGIN NOSUPERUSER NOBYPASSRLS;'
            f'GRANT USAGE ON SCHEMA public TO "{role}";'
            f'GRANT SELECT, INSERT, UPDATE, DELETE ON ALL TABLES IN SCHEMA public TO "{role}";'
            f'GRANT USAGE, SELECT ON ALL SEQUENCES IN SCHEMA public TO "{role}";'
            f'GRANT EXECUTE ON ALL FUNCTIONS IN SCHEMA public TO "{role}";'
        )

    async def setup(conn):
        if role:
            await conn.execute(f'SET ROLE "{role}"')

    pool = await asyncpg.create_pool(DSN, min_size=1, max_size=4, setup=setup)
    monkeypatch.setattr(main, "_DB_POOL", pool)
    out: dict = {"tenant": tenant}
    try:
        for field in (lab_field, bare_field):
            await admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id, lat, lon) "
                "VALUES ($1, $1, $2::uuid, 15.3, 44.2)",
                field,
                tenant,
            )
        today = date.today()
        out["sampled_on"] = (today - timedelta(days=10)).isoformat()
        _, out["approved_ids"] = await _seed_sample(
            admin,
            tenant=tenant,
            field=lab_field,
            status=approved_sample_status,
            sampled_on=today - timedelta(days=10),
            results=[
                ("ph", 7.9, "1", "saturated_paste_ph", "approved"),
                ("phosphorus_mg_kg", 8.0, "mg/kg", "olsen", "approved"),
            ],
        )
        # A newer sample whose results are not reviewed: not lab evidence.
        _, out["unapproved_ids"] = await _seed_sample(
            admin,
            tenant=tenant,
            field=lab_field,
            status="result_received",
            sampled_on=today - timedelta(days=2),
            results=[("phosphorus_mg_kg", 99.0, "mg/kg", "olsen", "unreviewed")],
        )
        # Another tenant's approved sample written against the same field id: never read.
        _, out["other_tenant_ids"] = await _seed_sample(
            admin,
            tenant=other,
            field=lab_field,
            status="approved",
            sampled_on=today - timedelta(days=1),
            results=[("phosphorus_mg_kg", 55.0, "mg/kg", "olsen", "approved")],
        )

        user = UserSchema(
            user_id="advisor", tenant_id=tenant, role=UserRole.MANAGER, name_ar="مستشار"
        )
        if approved_sample_status == "result_received":
            from api import lab_store
            from api.platform_runtime import tenant_connection

            async with tenant_connection(user) as conn:
                out["lab_context_soil"] = await lab_store.latest_soil_analysis(
                    conn, tenant_id=tenant, field_id=lab_field
                )
                out["bare_context_soil"] = await lab_store.latest_soil_analysis(
                    conn, tenant_id=tenant, field_id=bare_field
                )
        if check_wire:
            await _check_wire_context(monkeypatch, user, lab_field)
            return out
        for key, field in (("lab", lab_field), ("bare", bare_field)):
            pack = await field_ai_context_pack(
                field,
                days=730,
                include_weather=False,
                include_imagery=False,
                include_events=False,
                user=user,
            )
            pack = pack.model_dump(mode="json")
            out[f"{key}_pack"] = pack
            fetch = runtime._build_agent_tool_fetcher(
                field_state={"field_id": field}, ai_pack=pack, annotations={}
            )
            out[f"{key}_strict"] = fetch("generate_vra_prescription", {**_BASIS, "zones": _ZONES})
            out[f"{key}_estimated"] = fetch(
                "generate_vra_prescription", {**_BASIS, "zones": _ZONES, "allow_estimated": True}
            )
    finally:
        await pool.close()
        for field in (lab_field, bare_field):
            await admin.execute(
                "DELETE FROM soil_lab_results WHERE sample_id IN "
                "(SELECT sample_id FROM lab_samples WHERE field_id=$1)",
                field,
            )
            await admin.execute("DELETE FROM lab_samples WHERE field_id=$1", field)
            await admin.execute("DELETE FROM fields WHERE field_id=$1", field)
        if role:
            await admin.execute(
                f'REVOKE ALL ON ALL TABLES IN SCHEMA public FROM "{role}";'
                f'REVOKE ALL ON ALL SEQUENCES IN SCHEMA public FROM "{role}";'
                f'REVOKE ALL ON ALL FUNCTIONS IN SCHEMA public FROM "{role}";'
                f'REVOKE USAGE ON SCHEMA public FROM "{role}";'
                f'DROP ROLE "{role}"'
            )
        await admin.close()
    return out


@pytest.fixture(scope="module")
def scenario():
    mp = pytest.MonkeyPatch()
    try:
        yield asyncio.run(_scenario(mp))
    finally:
        mp.undo()


def test_field_context_budget_matches_the_http_body(monkeypatch):
    asyncio.run(_scenario(monkeypatch, check_wire=True))


def _levels(out):
    return {z["zone_id"]: z["evidence_level"] for z in out["prescription_zones"]}


def test_approved_owner_lab_reaches_the_prescription(scenario):
    out = scenario["lab_strict"]
    assert out["vra_prescription"] is not None, (
        "an approved lab result exists for this field and tenant, yet the prescription was "
        f"not produced from it: {out['readiness_gate']}"
    )
    assert set(_levels(out).values()) == {"lab_supported"}, _levels(out)
    assert out["readiness_gate"]["lab_evidence_source"] == "approved_soil_lab"


def test_prescription_carries_method_units_date_and_approval_ref(scenario):
    basis = scenario["lab_strict"]["vra_prescription"]["laboratory_basis"]
    assert basis["status"] == "approved_laboratory_results", basis
    by_analyte = {r["analyte"]: r for r in basis["results"]}
    # F-SN-01: only the fertilizer-relevant result (Olsen-P) is used; the approved pH is
    # reported as not eligible for a fertilizer rate, with its provenance, not dropped.
    assert set(by_analyte) == {"phosphorus_mg_kg"}, by_analyte
    not_used = {r["analyte"]: r for r in basis["not_eligible"]}
    assert set(not_used) == {"ph"}, not_used
    assert not_used["ph"]["reason"] == "analyte_not_relevant_to_product"
    p = by_analyte["phosphorus_mg_kg"]
    assert (p["depth_cm_from"], p["depth_cm_to"]) == (0.0, 30.0), "the sample depth travels"
    assert p["result_id"] == scenario["approved_ids"]["phosphorus_mg_kg"]
    assert p["method_code"] == "olsen"
    assert p["unit"] == "mg/kg"
    assert p["sampled_on"] == scenario["sampled_on"]
    assert p["approval_ref"] == f"soil_lab_results:{p['result_id']}"
    assert p["approved_at"], "the approval time must travel with the result"
    assert not_used["ph"]["method_code"] == "saturated_paste_ph"
    assert not_used["ph"]["unit"] == "1"


def test_unapproved_and_other_tenant_results_are_not_used(scenario):
    used = {
        r["result_id"]
        for r in scenario["lab_strict"]["vra_prescription"]["laboratory_basis"]["results"]
    }
    lineage = set(scenario["lab_strict"]["vra_prescription"]["source_lineage"]["lab_result_ids"])
    pack_ids = {r["result_id"] for r in scenario["lab_pack"]["approved_soil_lab"]["results"]}
    for leaked in list(scenario["unapproved_ids"].values()) + list(
        scenario["other_tenant_ids"].values()
    ):
        assert leaked not in used | lineage | pack_ids, f"result {leaked} must not be used"
    assert scenario["lab_pack"]["approved_soil_lab"]["tenant_id"] == scenario["tenant"]


def test_no_approved_lab_states_computed_without_laboratory_data(scenario):
    block = scenario["bare_pack"]["approved_soil_lab"]
    assert block["status"] == "unavailable" and block["results"] == [], block
    strict = scenario["bare_strict"]
    assert strict["vra_prescription"] is None
    assert strict["readiness_gate"]["reason"] == "missing_lab_results_or_estimation_consent"
    out = scenario["bare_estimated"]
    basis = out["vra_prescription"]["laboratory_basis"]
    assert basis["status"] == "computed_without_laboratory_data", basis
    assert basis["results"] == []
    assert out["readiness_gate"]["laboratory_basis"] == "computed_without_laboratory_data"


@pytest.mark.parametrize("key", ["lab_strict", "lab_estimated", "bare_estimated"])
def test_prescription_stays_review_required_and_not_machine_exportable(scenario, key):
    out = scenario[key]
    assert out["ready_for_machine_export"] is False
    assert out["readiness_gate"]["ready_for_machine_export"] is False
    assert out["vra_prescription"]["requires_agronomist_review"] is True
    assert "agronomist_review" in out["readiness_gate"]["required_before_export"]


def test_reopened_sample_keeps_approved_owner_evidence(monkeypatch):
    # W1-03: reopening a sample for another analyte does not withdraw its approved results.
    scenario = asyncio.run(_scenario(monkeypatch, approved_sample_status="result_received"))
    test_approved_owner_lab_reaches_the_prescription(scenario)
    test_prescription_carries_method_units_date_and_approval_ref(scenario)
    test_unapproved_and_other_tenant_results_are_not_used(scenario)
    soil = scenario["lab_context_soil"]
    assert soil["approved"] is True
    assert soil["phosphorus_mg_kg"] == 8.0
    assert soil["ph"] == 7.9
    assert scenario["bare_context_soil"] is None


def test_a_newer_field_composite_does_not_hide_a_zone_result(monkeypatch):
    """Before the fix the pack carried one sample, so the newest composite hid the zone's."""
    original = _seed_sample

    async def both_scopes(admin, **kw):
        if kw["status"] != "approved" or len(kw["results"]) != 2:
            return await original(admin, **kw)
        olsen, ph = ("mg/kg", "olsen", "approved"), ("1", "water_1_2_5", "approved")
        # (days before the composite, or None for undated; result). None of the later rows
        # measures the same thing at a known date, so none may replace the first two.
        for age, result in [
            (3, ("ph", 8.5, *ph)),
            (3, ("phosphorus_mg_kg", 18, *olsen)),
            (1, ("phosphorus_mg_kg", 800, "mg/kg", "total_p_digest", "approved")),
            (None, ("ph", 5.2, *ph)),
            (9, ("ph", 5.1, *ph)),  # older than the pH 8.5: replaced by it
        ]:
            day = None if age is None else kw["sampled_on"] - timedelta(days=age)
            sample_id, _ = await original(admin, **{**kw, "sampled_on": day, "results": [result]})
            await admin.execute(
                "UPDATE lab_samples SET sampling_origin=$1::jsonb WHERE sample_id=$2",
                json.dumps({"zone_id": " pz-3 "}),
                sample_id,
            )
        kw["results"] = [("ph", 5.5, *ph), ("phosphorus_mg_kg", 5, *olsen)]
        return await original(admin, **kw)

    monkeypatch.setitem(globals(), "_seed_sample", both_scopes)
    out = asyncio.run(_scenario(monkeypatch))
    pack = out["lab_pack"]
    got = {(r.get("zone_id"), r["value"]) for r in pack["approved_soil_lab"]["results"]}
    zone = {("pz-3", 8.5), ("pz-3", 18), ("pz-3", 800), ("pz-3", 5.2)}
    assert got == zone | {(None, 5.5), (None, 5)}

    from services.ai_agronomist import ai_evidence_runtime as runtime

    fetch = runtime._build_agent_tool_fetcher(
        field_state={"field_id": pack["field_id"]}, ai_pack=pack, annotations={}
    )
    lime = fetch(
        "generate_vra_prescription",
        {"zones": _ZONES, "product_type": "lime", "base_rate": 1, "allow_estimated": True},
    )
    assert lime["readiness_gate"]["reason"] == "soil_ph_not_acid"
    assert out["lab_estimated"]["prescription_zones"][2]["rate"] == 120


def _read_block(samples, *, reader_tenant=None, whole=False):
    """``read_approved_soil_lab`` over ``samples`` of one new field, read as the admin role.

    The admin bypasses row security, so only the query's own filters are under test. Each
    sample is ``{"age": days or None, "result": (analyte, value, method), ...column values}``.
    """
    _platform()
    from api import lab_store

    async def run():
        admin = await asyncpg.connect(ADMIN_DSN)
        tenant, field = str(uuid.uuid4()), f"g9-read-{uuid.uuid4().hex[:8]}"
        try:
            await admin.execute(
                "INSERT INTO fields (field_id, name, tenant_id, lat, lon) "
                "VALUES ($1, $1, $2::uuid, 15.3, 44.2)",
                field,
                tenant,
            )
            for sample in samples:
                analyte, value, method = sample["result"]
                age = sample["age"]
                sample_id, _ = await _seed_sample(
                    admin,
                    tenant=tenant,
                    field=field,
                    status=sample.get("status", "approved"),
                    sampled_on=None if age is None else date.today() - timedelta(days=age),
                    results=[
                        (analyte, value, "1" if analyte == "ph" else "mg/kg", method, "approved")
                    ],
                )
                await admin.execute(
                    "UPDATE lab_samples SET depth_cm_to=$1 WHERE sample_id=$2",
                    sample.get("depth_to", 30),
                    sample_id,
                )
            user = SimpleNamespace(tenant_id=reader_tenant or tenant)
            warnings: list = []
            block = await lab_store.read_approved_soil_lab(admin, user, field, warnings)
            if whole:
                return len(block["results"]), block["reason"]
            assert warnings == []
            return sorted((r["value"], r["depth_cm_to"]) for r in block["results"])
        finally:
            await admin.execute(
                "DELETE FROM soil_lab_results WHERE sample_id IN "
                "(SELECT sample_id FROM lab_samples WHERE field_id=$1)",
                field,
            )
            await admin.execute("DELETE FROM lab_samples WHERE field_id=$1", field)
            await admin.execute("DELETE FROM fields WHERE field_id=$1", field)
            await admin.close()

    return asyncio.run(run())


def _olsen(value, age, method="olsen", **over):
    return {"result": ("phosphorus_mg_kg", value, method), "age": age, **over}


@pytest.mark.parametrize(
    "samples, expected",
    [
        pytest.param([_olsen(80, 400), _olsen(5, 5)], [(5, 30)], id="newer replaces older"),
        pytest.param(
            [_olsen(80, 400, " Olsen "), _olsen(5, 5, "olsen_p")], [(5, 30)], id="one method"
        ),
        pytest.param(
            [_olsen(80, 400, "bray_1"), _olsen(5, 5)], [(5, 30), (80, 30)], id="two methods"
        ),
        pytest.param(
            [_olsen(80, 400, None), _olsen(5, 5)], [(5, 30), (80, 30)], id="undeclared method"
        ),
        pytest.param(
            [_olsen(80, 400, depth_to=20), _olsen(5, 5)], [(5, 30), (80, 20)], id="two depths"
        ),
        pytest.param([_olsen(80, 9), _olsen(5, 5, status="rejected")], [(80, 30)], id="rejected"),
        pytest.param([_olsen(80, 9), _olsen(5, 5, status="cancelled")], [(80, 30)], id="cancelled"),
        pytest.param([_olsen(80, 9), _olsen(5, -3)], [(80, 30)], id="dated in the future"),
        pytest.param([_olsen(80, 9), _olsen(5, None)], [(5, 30), (80, 30)], id="undated"),
    ],
)
def test_the_advisor_read_keeps_the_latest_valid_result_of_each_measurement(samples, expected):
    assert _read_block(samples) == expected


def test_the_advisor_read_filters_the_tenant_itself():
    samples = [_olsen(80, 9)]
    assert _read_block(samples) == [(80, 30)]
    assert _read_block(samples, reader_tenant=str(uuid.uuid4())) == []


@pytest.mark.parametrize(
    "count, expected", [(256, (256, None)), (257, (0, "too_many_soil_lab_results"))]
)
def test_the_advisor_gets_every_result_or_none(count, expected):
    # Each method is a measurement of its own, so none replaces another.
    samples = [_olsen(5, 9, f"method_{i}") for i in range(count)]
    assert _read_block(samples, whole=True) == expected
