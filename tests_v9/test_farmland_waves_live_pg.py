"""Farmland levelling and reclamation evidence read the field on a real PostGIS.

The levelling design asks PostgreSQL for the field's current boundary, projected to the survey's
UTM zone, and the reclamation evidence asks it for the field's farm and geometry. Both ran only
against connection doubles, which run no SQL: no projection, no row security, no grant. Here the
requests go through the real router and the real tenant connection, as the restricted role.

The survey, the elevations and the identities are synthetic; soil-service is answered at the HTTP
boundary by its own product builders.

Runs in the Integration Tests job with ``FARMLAND_WAVES_CERTIFICATION_REQUIRED=1``, which turns a
missing database into a failure instead of a skip.
"""

from __future__ import annotations

import json
import os
from copy import copy
from uuid import uuid4

import pytest

from tests_v9.test_farmland_drainage_decision_evidence import (  # noqa: F401
    _BOUNDARY,
    _reclamation,
    client,
    owner_builders,
)
from tests_v9.test_farmland_earthworks_cost_consumer import URL, _design, _payload

pytestmark = pytest.mark.integration
REQUIRED = "FARMLAND_WAVES_CERTIFICATION_REQUIRED"


class Farm:
    """One tenant's farms, fields and grants, written as the tenant's owner."""

    def __init__(self, pool, app, admin):
        from core.canonical_schemas import UserRole, UserSchema

        self.pool, self.app, self.admin, self.role = pool, app, admin, UserRole
        self.schema, self.tenant = UserSchema, str(uuid4())
        self.owner = self.person(UserRole.OWNER)
        self.farm = f"farm-{uuid4().hex[:12]}"

    def person(self, role, tenant=None):
        return self.schema(
            user_id=str(uuid4()), tenant_id=tenant or self.tenant, role=role, name_ar="اصطناعي"
        )

    async def run(self, sql, *args):
        from api import platform_runtime

        async with platform_runtime.tenant_connection(self.owner) as conn:
            return await conn.fetch(sql, *args)

    async def add_farm(self, farm_id):
        await self.run(
            "INSERT INTO farms (farm_id, name, tenant_id) VALUES ($1, $1, $2::uuid)",
            farm_id,
            self.tenant,
        )

    async def add_field(self, geometry, farm_id="", field_id=None):
        """``farm_id=""`` is the tenant's first farm; ``None`` is a field without a farm."""
        field_id = field_id or f"pivot-{uuid4().hex[:12]}"
        await self.run(
            "INSERT INTO fields (field_id, name, tenant_id, farm_id, geometry)"
            " VALUES ($1, $1, $2::uuid, $3, $4::jsonb)",
            field_id,
            self.tenant,
            self.farm if farm_id == "" else farm_id,
            None if geometry is None else json.dumps(geometry),
        )
        return field_id

    async def grant(self, user, farm_id, active=True):
        # The app reads grants and never writes them; production takes that right back.
        await self.admin.execute(
            "INSERT INTO farm_access_grants (tenant_id, user_id, farm_id, is_active, granted_by)"
            " VALUES ($1::uuid, $2, $3, $4, $5) ON CONFLICT (tenant_id, user_id, farm_id)"
            " DO UPDATE SET is_active = EXCLUDED.is_active, granted_by = EXCLUDED.granted_by",
            self.tenant,
            str(user.user_id),
            farm_id,
            active,
            str(self.owner.user_id),
        )

    async def boundary(self, pivot="A", srid=32638):
        """The survey's own rectangle, as the longitude and latitude a field stores."""
        ring = _payload(pivot)["earthworks_cost_scenario"]["outer"]
        async with self.pool.acquire() as conn:
            return json.loads(
                await conn.fetchval(
                    "SELECT ST_AsGeoJSON(ST_Transform("
                    "ST_SetSRID(ST_GeomFromGeoJSON($1), $2::integer), 4326), 15)",
                    json.dumps({"type": "Polygon", "coordinates": [[*ring, ring[0]]]}),
                    srid,
                )
            )

    async def post(self, user, body):
        return await self.send(user, json=body)

    async def send(self, user, method="POST", url=URL, **sent):
        import httpx
        from api.platform_runtime import get_current_user

        # As in the platform: each request makes its own user, whose farms are not read yet.
        self.app.dependency_overrides[get_current_user] = lambda: copy(user)
        async with httpx.AsyncClient(
            transport=httpx.ASGITransport(app=self.app), base_url="http://platform.test"
        ) as http:
            return await http.request(method, url, **sent)


@pytest.fixture
async def farm(monkeypatch):
    dsn, admin_dsn = os.getenv("TEST_DATABASE_URL"), os.getenv("TEST_DATABASE_ADMIN_URL")
    if os.getenv(REQUIRED) != "1":
        pytest.skip(f"requires the restricted-role step ({REQUIRED}=1)")
    assert dsn and admin_dsn, "TEST_DATABASE_URL and TEST_DATABASE_ADMIN_URL are required"
    import asyncpg
    from api import farm_scope, main, platform_runtime  # noqa: F401
    from api.routers import economics
    from fastapi import FastAPI

    pool = await asyncpg.create_pool(dsn, min_size=1, max_size=4, timeout=5)
    admin = await asyncpg.connect(admin_dsn, timeout=5)
    try:
        async with pool.acquire() as conn:
            assert await conn.fetchval(
                "SELECT NOT (rolsuper OR rolbypassrls) FROM pg_roles WHERE rolname = current_user"
            ), "the certification needs a role that row security binds"
        monkeypatch.setattr(platform_runtime, "_DB_POOL", pool)
        monkeypatch.delenv("SAHOOL_FARM_SCOPE_ENFORCE", raising=False)
        app = FastAPI()
        app.include_router(economics.router)
        made = Farm(pool, app, admin)
        await made.add_farm(made.farm)
        try:
            yield made
        finally:
            for table in ("fields", "farm_access_grants", "farms"):
                await admin.execute(f"DELETE FROM {table} WHERE tenant_id = $1::uuid", made.tenant)
    finally:
        await admin.close()
        await pool.close()


def design(field_id, **changes):
    body = _design()
    body["levelling_design"].update(field_id=field_id, **changes)
    return body


async def test_levelling_measures_the_fields_own_boundary(farm):
    field = await farm.add_field(await farm.boundary())
    body = design(
        field,
        topsoil_strip_depth_m=0.1,
        topsoil_scope="worked_cells",
        swell_pct=10,
        shrink_pct=20,
        section={
            "start": [500050, 1700050],
            "end": [500950, 1700050],
            "interval_m": 100,
            "half_width_m": 100,
        },
    )
    response = await farm.post(farm.owner, body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["field_id"] == field and result["geometry_version"] == 1
    assert result["review_only"] is True and result["execution_authorized"] is False
    assert result["survey_accuracy_verified"] is False and result["input_basis"] == "synthetic"
    assert "survey_csv" not in response.text and "quoted_cost" not in result
    assert result["status"] == "complete"
    q = result["design"]
    # The projection there and back moves a corner by less than a millimetre.
    assert q["coverage"]["measured_area_m2"] == pytest.approx(500000, abs=5)
    assert q["cut"]["volume_m3"] == pytest.approx(250000, abs=5)
    assert q["fill"]["volume_m3"] == pytest.approx(250000, abs=5)
    assert q["topsoil"]["strip_volume_m3"] == pytest.approx(50000, abs=1)
    assert q["topsoil"]["respread_volume_m3"] == pytest.approx(50000, abs=1)
    assert q["cut_loose_volume_m3"] == pytest.approx(275000, abs=5)
    assert q["fill_bank_volume_required_m3"] == pytest.approx(312500, abs=7)
    assert len(q["costing_quantity_items"]) == 4
    section = q["sections"]
    assert section["longitudinal"][0]["existing_m"] == 101
    assert section["longitudinal"][-1]["existing_m"] == 99
    assert len(section["transverse"]) == 10
    assert section["transverse"][0]["samples"][0]["inside_boundary"] is False


async def test_a_boundary_saved_again_is_another_design(farm):
    boundary = await farm.boundary()
    field = await farm.add_field(boundary)
    first = (await farm.post(farm.owner, design(field))).json()
    assert (await farm.post(farm.owner, design(field))).json()["design_digest"] == (
        first["design_digest"]
    )
    await farm.run(
        "UPDATE fields SET geometry_version = geometry_version + 1 WHERE field_id = $1", field
    )
    again = (await farm.post(farm.owner, design(field))).json()
    assert again["geometry_version"] == first["geometry_version"] + 1
    assert again["design_digest"] != first["design_digest"]
    stale = await farm.post(farm.owner, design(field, expected_geometry_version=1))
    assert (stale.status_code, stale.json()["detail"]) == (409, "field_geometry_changed")


async def test_levelling_asks_for_the_farm_even_before_the_switch(farm):
    boundary = await farm.boundary()
    other = f"farm-{uuid4().hex[:12]}"
    await farm.add_farm(other)
    field, homeless = await farm.add_field(boundary), await farm.add_field(boundary, None)
    manager = farm.person(farm.role.MANAGER)

    async def answers(field_id):
        return (await farm.post(manager, design(field_id))).status_code

    assert await answers(field) == 404
    await farm.grant(manager, other)
    assert await answers(field) == 404
    await farm.grant(manager, farm.farm)
    assert await answers(field) == 200
    assert await answers(homeless) == 404
    assert (await farm.post(farm.owner, design(homeless))).status_code == 200
    await farm.grant(manager, farm.farm, active=False)
    assert await answers(field) == 404


async def test_levelling_answers_a_viewer_before_it_reads_the_field(farm):
    field, viewer = await farm.add_field(await farm.boundary()), farm.person(farm.role.VIEWER)
    await farm.grant(viewer, farm.farm)
    assert (await farm.post(viewer, design(field))).status_code == 403
    # A field that does not exist is a 404 only for somebody who may ask.
    assert (await farm.post(viewer, design("no-such-field"))).status_code == 403
    assert (await farm.post(farm.owner, design("no-such-field"))).status_code == 404


async def test_levelling_never_reads_another_tenants_field(farm):
    field = await farm.add_field(await farm.boundary())
    stranger = farm.person(farm.role.OWNER, tenant=str(uuid4()))
    assert (await farm.post(stranger, design(field))).status_code == 404
    assert (await farm.post(farm.owner, design(field))).status_code == 200


# A boundary that crosses itself, or is no GeoJSON, cannot be stored: the database refuses it.
@pytest.mark.parametrize(
    "case", ["none", "multi", "other_zone", "zone_to_the_west", "south", "point"]
)
async def test_a_boundary_that_cannot_be_projected_is_refused_by_name(farm, case):
    good = await farm.boundary()
    ring = good["coordinates"][0]
    geometry = {
        "none": None,
        "multi": {"type": "MultiPolygon", "coordinates": [good["coordinates"]]},
        "other_zone": {
            "type": "Polygon",
            "coordinates": [[[x + 6, y] for x, y in ring]],
        },
        "zone_to_the_west": {
            "type": "Polygon",
            "coordinates": [[[x - 6, y] for x, y in ring]],
        },
        "south": {"type": "Polygon", "coordinates": [[[x, -y] for x, y in ring]]},
        "point": {"type": "Point", "coordinates": ring[0]},
    }[case]
    field = await farm.add_field(geometry)
    response = await farm.post(farm.owner, design(field))
    assert (response.status_code, response.json()["detail"]) == (
        422,
        "field_boundary_or_zone_unavailable",
    )


async def test_a_partial_survey_is_never_an_export(farm):
    field = await farm.add_field(await farm.boundary())
    body = _design(partial=True)
    body["levelling_design"]["field_id"] = field
    response = await farm.post(farm.owner, body)
    assert response.status_code == 200, response.text
    result = response.json()
    assert result["status"] == "partial_coverage"
    assert result["design"]["coverage"]["unmeasured_area_m2"] == pytest.approx(10000, abs=1)
    assert "quantities" not in result["design"]
    assert "costing_quantity_items" not in result["design"]


async def test_no_supported_cell_is_not_a_zero_volume(farm):
    field = await farm.add_field(await farm.boundary())
    response = await farm.post(farm.owner, design(field, min_points_per_cell=2))
    assert response.status_code == 422
    assert "volume_m3" not in response.text


@pytest.mark.parametrize(
    "bad",
    [
        "outer",
        "tenant_id",
        "partial_override",
        "mixed",
        "degrees",
        "datum",
        "off_field",
        "excess",
        "topsoil",
        "csv",
        "nul",
    ],
)
async def test_a_bad_design_is_refused_without_echoing_the_survey(farm, bad):
    p = design(await farm.add_field(await farm.boundary()))
    d = p["levelling_design"]
    if bad == "partial_override":
        d["accept_partial_coverage"] = True
    elif bad == "mixed":
        p.update(area_ha=50, yield_t_per_ha=4, price_per_t=300)
    elif bad == "degrees":
        d["plane"]["crs"] = "EPSG:4326"
    elif bad == "datum":
        d["plane"]["vertical_datum"] = "unrelated"
    elif bad == "off_field":
        d["survey_csv"] = _payload("B")["earthworks_cost_scenario"]["survey_csv"]
    elif bad == "excess":
        d["section"] = {
            "start": [500050, 1700050],
            "end": [500950, 1700050],
            "interval_m": 0.1,
            "half_width_m": 200,
        }
    elif bad == "topsoil":
        d["topsoil_strip_depth_m"] = 0.1
    elif bad == "nul":
        d["field_id"] += "\x00"
    elif bad == "csv":
        d["survey_csv"] += "invalid\n"
    else:
        d[bad] = "untrusted"
    response = await farm.post(farm.owner, p)
    assert response.status_code == 422
    assert "BASE-A" not in response.text


async def test_the_owners_reclamation_reaches_both_decision_routes_and_chat(
    farm,
    monkeypatch,
    owner_builders,  # noqa: F811
):
    from types import SimpleNamespace
    from unittest.mock import AsyncMock

    import api.main  # noqa: F401
    import httpx
    from api import platform_runtime
    from api.routers import crop_twin, decision_dispatch, field_ai_context
    from fastapi.testclient import TestClient

    from services.ai_agronomist import ai_evidence_runtime as runtime
    from services.ai_agronomist import main
    from tests_v9.test_b6m4_structured_advisory import rehash, state

    TENANT, FIELD = farm.tenant, await farm.add_field(_BOUNDARY)
    p = _reclamation(owner_builders)
    p.update(field_id=FIELD, tenant_id=TENANT)
    p["provenance"].update(
        drainage_need_source="stored_drainage_assessment",
        drainage_assessment_product_id="da1",
        drainage_assessment_snapshot_digest="a" * 64,
        owner_source_readback={"drainage_assessment_source": "matched_at_read"},
    )
    user = farm.person(farm.role.MANAGER)
    await farm.grant(user, farm.farm)
    other = f"farm-{uuid4().hex[:12]}"
    await farm.add_farm(other)

    async def move(farm_id):
        await farm.run("UPDATE fields SET farm_id = $2 WHERE field_id = $1", FIELD, farm_id)

    def transport(request):
        if request.url.path in ("/v1/search", "/v1/edges"):
            return httpx.Response(200, json={"annotations": [], "edges": []})
        assert request.url.path == f"/v1/fields/{FIELD}/soil/reclamation-assessment"
        # The transaction is over before the soil owner is asked: no pooled connection waits.
        assert farm.pool.get_idle_size() == farm.pool.get_size()
        assert request.headers["X-Tenant-Id"] == TENANT
        assert request.headers["X-Agent-Token"] == "test-only"
        return httpx.Response(200, json=p)

    original = httpx.AsyncClient
    monkeypatch.setattr(
        httpx, "AsyncClient", lambda **kw: original(transport=httpx.MockTransport(transport), **kw)
    )
    monkeypatch.setattr(client, "_soil_token", lambda: "test-only")
    monkeypatch.setenv("SAHOOL_DECISION_DISPATCH", "true")
    req = decision_dispatch.UnifiedDecisionRequest(field_id=FIELD, signals=[])
    reconciliation = await decision_dispatch.unified_decision_endpoint(req, user)
    block = reconciliation.pop("reclamation_evidence")
    assert reconciliation["dry_run"] is True
    _, context = await crop_twin._preview_spatial_context(
        SimpleNamespace(georag=None, field_id=FIELD), user
    )
    assert context["reclamation_evidence"] == block
    assert context["field_geometry"] == _BOUNDARY
    await move(other)
    assert await decision_dispatch.unified_decision_endpoint(req, user) == reconciliation
    assert await client.read_reclamation_context(user, "../pivot") is None
    await move(farm.farm)

    monkeypatch.setattr(
        field_ai_context, "_fetch_field_profile", AsyncMock(return_value=({}, None))
    )
    for attr in (
        "_optional_events",
        "_optional_alerts",
        "_optional_recommendations",
        "_optional_drawings",
    ):
        monkeypatch.setattr(field_ai_context, attr, AsyncMock(return_value=({}, None)))
    monkeypatch.setattr(
        field_ai_context, "_optional_active_season", AsyncMock(return_value=(None, None))
    )
    monkeypatch.setattr(field_ai_context, "load_tenant_ai_policy_row", AsyncMock(return_value=None))
    monkeypatch.setattr(
        field_ai_context.lab_store, "read_approved_soil_lab", AsyncMock(return_value={})
    )
    monkeypatch.setattr(
        "api.harvest_models.read_harvest_context", AsyncMock(return_value=(None, None))
    )
    monkeypatch.setattr(field_ai_context, "_owner_reads", AsyncMock(return_value=({}, {}, {}, {})))
    live_pack = await field_ai_context.field_ai_context_pack(FIELD, days=730, user=user)
    assert len(live_pack.model_dump_json().encode()) <= 36000
    assert live_pack.reclamation_evidence == block
    # Bind the generic advisory fixture to the actual field created by this PG test.
    # The outer state and the owner pack must name the same field; rehash the state.
    stable = rehash({**state(), "field_id": FIELD})
    stable["ai_context_pack"] = live_pack.model_dump(mode="json")
    monkeypatch.setattr(runtime, "_fetch_canonical_field_state", AsyncMock(return_value=stable))
    monkeypatch.setenv("AI_GENERATION_ENABLED", "false")
    audit = AsyncMock(return_value={"status": "recorded", "persisted": True})
    monkeypatch.setattr(runtime, "_record_ai_advice_event", audit)

    def chat(headers=None, **more):
        response = TestClient(main.app).post(
            "/v1/chat",
            json={"field_id": FIELD, "question": "ما تقدير الجبس وتصنيف الأرض؟"} | more,
            headers={"X-Tenant-Id": TENANT} | (headers or {}),
        )
        assert response.status_code == 200
        return response.json()

    body = chat()
    ref = f"soil-service:reclamation:{block['evidence_digest']}"
    assert ref in body["evidence_ids"] and ref in audit.await_args.kwargs["evidence_ids"]
    assert body["reclamation_evidence"] == block
    assert "تقدير الجبس" in body["answer_ar"] and "صنف قدرة الأرض" in body["answer_ar"]
    assert "لا تجيز التنفيذ" in body["answer_ar"] and "private-lab-ref" not in repr(body)
    assert (
        "reclamation_evidence"
        not in body["annotations"]["canonical_field_state"]["ai_context_pack"]
    )
    # The same intact block, sent by a service caller instead of read from the owner.
    monkeypatch.setenv("SAHOOL_AGENT_TOKEN", "service-token")
    # Keep a negative control for the original mismatched-field fixture.
    wrong_scope = rehash({**stable, "field_id": "field-contract-test"})
    refused = TestClient(main.app).post(
        "/v1/chat",
        json={
            "field_id": FIELD,
            "question": "ما تقدير الجبس وتصنيف الأرض؟",
            "current_field_state": wrong_scope,
        },
        headers={"X-Tenant-Id": TENANT, "X-Agent-Token": "service-token"},
    )
    assert refused.status_code == 403
    assert refused.json()["detail"] == "current_field_state_scope_mismatch"
    handed = chat(
        {"X-Agent-Token": "service-token"}, current_field_state=json.loads(json.dumps(stable))
    )
    assert "reclamation_evidence" not in handed and ref not in handed["evidence_ids"]
    assert "تقدير الجبس" not in handed["answer_ar"]
    stable["ai_context_pack"]["reclamation_evidence"]["tenant_id"] = "other-tenant"
    rejected = chat()
    assert "reclamation_evidence" not in rejected and ref not in rejected["evidence_ids"]
    assert "other-tenant" not in repr(rejected)


async def test_a_few_marks_do_not_pass_for_a_measured_field(farm):
    """Any cell within the radius the caller chose has a height; the answer says how far from a mark."""
    field = await farm.add_field(await farm.boundary())
    full = (await farm.post(farm.owner, design(field))).json()["design"]
    assert full["rtk_grid_provenance"]["farthest_cell_from_point_m"] == pytest.approx(0, abs=0.01)
    body = design(field, search_radius_m=10000)
    survey = body["levelling_design"]["survey_csv"].splitlines()
    body["levelling_design"]["survey_csv"] = "\n".join(survey[:4]) + "\n"
    response = await farm.post(farm.owner, body)
    assert response.status_code == 200, response.text
    sparse = response.json()["design"]["rtk_grid_provenance"]
    assert sparse["points_used"] == 3
    # The three marks are the west column's southern ones; the far cell is the north-east one.
    assert sparse["farthest_cell_from_point_m"] == pytest.approx((900**2 + 200**2) ** 0.5, abs=0.1)


@pytest.mark.parametrize("off_by, status", [(0.0, 200), (0.009, 200), (0.05, 422)])
async def test_a_mark_on_the_edge_belongs_to_the_field_within_its_accuracy(farm, off_by, status):
    field = await farm.add_field(await farm.boundary())
    body = design(field)
    marks = [(500000 - off_by, 1700123.457), (500333.333, 1700500 + off_by), (500000, 1700000)]
    body["levelling_design"]["survey_csv"] += "".join(
        f"EDGE-{i},{x:.3f},{y:.3f},101,EPSG:32638,"
        "rtk_fixed,0.01,0.015,2026-11-20T08:00:00+03:00,1.8,BASE-A,EGM2008\n"
        for i, (x, y) in enumerate(marks)
    )
    assert (await farm.post(farm.owner, body)).status_code == status


@pytest.mark.parametrize(
    "mark",
    [(499950, 1700000), (501080, 1700000), (501080, 1700500), (500000, 1699940), (500000, 1700560)],
    ids=["west", "east", "north-east", "south", "north"],
)
async def test_a_mark_in_line_with_an_edge_but_past_its_corner_is_outside(farm, mark):
    """The distance is to the edge as far as it goes, not to the line it lies on."""
    field = await farm.add_field(await farm.boundary())
    body = design(field)
    assert (await farm.post(farm.owner, body)).status_code == 200, "every other mark is inside"
    body["levelling_design"]["survey_csv"] += (
        f"PAST,{mark[0]},{mark[1]},101,EPSG:32638,"
        "rtk_fixed,0.01,0.015,2026-11-20T08:00:00+03:00,1.8,BASE-A,EGM2008\n"
    )
    assert (await farm.post(farm.owner, body)).status_code == 422


async def test_a_mark_inside_a_hole_is_not_in_the_field(farm):
    boundary = await farm.boundary()
    ring = boundary["coordinates"][0]
    (west, south), (east, north) = ring[0], ring[2]

    def at(x, y):
        return [west + (east - west) * x, south + (north - south) * y]

    # Around the centre of one cell, 100 m wide in a field of 1000 m by 500 m.
    boundary["coordinates"].append(
        [at(0.52, 0.44), at(0.58, 0.44), at(0.58, 0.56), at(0.52, 0.56), at(0.52, 0.44)]
    )
    field = await farm.add_field(boundary)
    response = await farm.post(farm.owner, design(field))
    assert response.status_code == 422, response.text
    body = design(field)
    marks = body["levelling_design"]["survey_csv"].splitlines()
    body["levelling_design"]["survey_csv"] = "\n".join(m for m in marks if "A-5-2," not in m)
    assert (await farm.post(farm.owner, body)).status_code == 200


async def test_a_mark_left_out_is_not_near_any_cell(farm):
    """The distance is to a mark that was used, not to one left out as an outlier."""
    field = await farm.add_field(await farm.boundary())
    body = design(field, search_radius_m=150, exclude_flagged_outliers=True)
    flat = _payload(profile="grade")["earthworks_cost_scenario"]["survey_csv"]
    body["levelling_design"]["survey_csv"] = flat.replace(
        "A-2-2,500250,1700250,100.0,", "A-2-2,500250,1700250,140.0,"
    )
    assert "140.0" in body["levelling_design"]["survey_csv"]
    response = await farm.post(farm.owner, body)
    assert response.status_code == 200, response.text
    told = response.json()["design"]["rtk_grid_provenance"]
    assert told["excluded_outlier_ids"] == ["A-2-2"]
    assert told["farthest_cell_from_point_m"] == pytest.approx(100, abs=0.1)


@pytest.mark.parametrize("line_end", ["\n", "\r", "\v", "\x85", "\u2028"])
@pytest.mark.parametrize(
    "where",
    "budget misspelled top other_name value list nested text key keys rows cells".split(),
)
async def test_no_refusal_echoes_a_survey(farm, where, line_end):
    lines = _payload()["earthworks_cost_scenario"]["survey_csv"].splitlines()
    survey = line_end.join(lines)
    budget = {key: v for key, v in _payload().items() if key != "earthworks_cost_scenario"}
    body = {
        "budget": {**_payload(), "area_ha": "many"},
        "misspelled": {"levelling_desing": {"survey_csv": survey}},
        "top": {"survey_csv": survey},
        "other_name": {"survey": survey},
        "value": {**budget, "area_ha": survey},
        "text": survey,
        "key": {**budget, "costs": {survey: "many"}},
        "keys": {**budget, "costs": {line[:40]: "many" for line in lines}},
        "list": [{"survey_csv": survey}],
        "nested": {**budget, "lifecycle_scenario": {"survey_csv": survey}},
        "rows": {"survey_csv": lines},
        "cells": [line.split(",") for line in lines],
    }[where]
    response = await farm.post(farm.owner, body)
    assert response.status_code == 422, response.text
    assert "BASE-A" not in response.text
    assert not [line for line in lines[1:] if line.split(",")[0] + "," in response.text]
    assert all(error["loc"] and error["msg"] for error in response.json()["detail"])


async def test_no_refusal_echoes_a_survey_sent_as_a_form_or_a_query(farm):
    survey = _payload()["earthworks_cost_scenario"]["survey_csv"]
    for sent in (
        {"data": {"survey": survey}},
        {"content": survey, "headers": {"Content-Type": "text/csv"}},
        {
            "method": "GET",
            "url": f"{URL.rsplit('/', 1)[0]}/break-even",
            "params": {"area_ha": survey},
        },
    ):
        response = await farm.send(farm.owner, **sent)
        assert response.status_code == 422, response.text
        assert "BASE-A" not in response.text


async def test_a_short_budget_is_told_what_it_sent(farm):
    response = await farm.post(farm.owner, {"area_ha": "many"})
    assert response.status_code == 422
    assert "many" in [error.get("input") for error in response.json()["detail"]]


@pytest.mark.parametrize("size, repeated", [(300, True), (301, False)])
async def test_only_a_request_of_300_characters_is_repeated(farm, size, repeated):
    word = "m" * (size - len(repr({"area_ha": ""})))
    response = await farm.post(farm.owner, {"area_ha": word})
    assert response.status_code == 422 and (word in response.text) is repeated


@pytest.mark.parametrize("size, repeated", [(40, True), (41, False)])
async def test_only_a_name_of_40_characters_is_repeated(farm, size, repeated):
    response = await farm.post(farm.owner, {"costs": {"x" * size: "many"}})
    assert response.status_code == 422
    assert any("x" * size in error["loc"] for error in response.json()["detail"]) is repeated
