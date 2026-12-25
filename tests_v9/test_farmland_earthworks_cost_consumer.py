"""RTK -> earthworks -> feasibility BOQ, using the existing engines through HTTP.

All coordinates, elevations, prices and tenant identities are synthetic.
No database ownership, survey certification or operational approval is implied.
"""

from __future__ import annotations

import sys
from pathlib import Path
from uuid import uuid4

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

ROOT = Path(__file__).resolve().parents[1]
sys.path.insert(0, str(ROOT / "services" / "sahool-platform"))

from api import main  # noqa: E402
from api.routers import economics  # noqa: E402

pytestmark = pytest.mark.unit
URL = "/api/v1/economics/feasibility"
HEADER = (
    "point_id,x,y,z,crs,fix_type,horizontal_accuracy_m,vertical_accuracy_m,"
    "observed_at,antenna_height_m,base_station_id,vertical_datum"
)


def _payload(pivot="A", partial=False, profile="split"):
    # Two independent 50-ha rectangles within a synthetic 180-ha scenario.
    # The other 80 ha are deliberately not evaluated.
    x = 500000 + (2000 if pivot == "B" else 0)
    y = 1700000
    dz = 1.0 if pivot == "A" else 0.5
    rows = []
    for c in range(10):
        for r in range(5):
            if partial and c == r == 0:
                continue
            sign = {"split": 1 if c < 5 else -1, "cut": 1, "fill": -1, "grade": 0}[profile]
            z = 100 + sign * dz
            rows.append(
                f"{pivot}-{c}-{r},{x + 50 + 100 * c},{y + 50 + 100 * r},{z},EPSG:32638,"
                "rtk_fixed,0.01,0.015,2026-11-20T08:00:00+03:00,1.8,BASE-A,EGM2008"
            )
    return {
        "area_ha": 50,
        "yield_t_per_ha": 4,
        "price_per_t": 300,
        "total_cost": 10000,
        "earthworks_cost_scenario": {
            "input_basis": "synthetic",
            "survey_ref": f"fixture:180ha/{pivot}/survey",
            "survey_csv": HEADER + "\n" + "\n".join(rows) + "\n",
            "boundary_crs": "EPSG:32638",
            "outer": [[x, y], [x + 1000, y], [x + 1000, y + 500], [x, y + 500]],
            "plane": {
                "reference_x": x,
                "reference_y": y,
                "reference_elevation_m": 100,
                "main_slope_pct": 0,
                "cross_slope_pct": 0,
                "main_axis_azimuth_deg": 0,
                "crs": "EPSG:32638",
                "vertical_datum": "EGM2008",
            },
            "cell_size_m": 100,
            "search_radius_m": 1,
            "min_points_per_cell": 1,
            "exclude_flagged_outliers": False,
            "currency": "YER",
            "unit_rates": [
                {
                    "item_code": "EW-CUT",
                    "unit": "m3",
                    "unit_price": 2.0,
                    "service_life_years": 20,
                    "source_ref": "synthetic cut rate",
                },
                {
                    "item_code": "EW-FILL",
                    "unit": "m3",
                    "unit_price": 3.0,
                    "service_life_years": 20,
                    "source_ref": "synthetic fill rate",
                },
            ],
        },
    }


@pytest.fixture
def client():
    app = FastAPI()
    app.include_router(economics.router)
    user = main.UserSchema(
        user_id=str(uuid4()),
        tenant_id=str(uuid4()),
        role=main.UserRole.OWNER,
        name_ar="synthetic",
    )
    app.dependency_overrides[main.get_current_user] = lambda: user
    with TestClient(app) as http:
        yield http, app


def test_two_pivots_compute_and_price_actual_rtk_design(client):
    http, _ = client
    digests = []
    for pivot, quantity in (("A", 250000), ("B", 125000)):
        p = _payload(pivot)
        baseline = {k: v for k, v in p.items() if k != "earthworks_cost_scenario"}
        before = http.post(URL, json=baseline)
        response = http.post(URL, json=p)
        assert before.status_code == response.status_code == 200
        data = response.json()
        q = data.pop("earthworks_cost_scenario")
        assert data == before.json()
        assert q["status"] == "estimated"
        assert q["design"]["boundary"]["polygon_area_m2"] == pytest.approx(500000)
        assert q["design"]["coverage"]["measured_fraction"] == 1
        assert q["design"]["cut"]["volume_m3"] == pytest.approx(quantity)
        assert q["design"]["fill"]["volume_m3"] == pytest.approx(quantity)
        assert q["quoted_cost"] == pytest.approx(5 * quantity)
        assert all(
            item["quantity_source_digest"] == q["design"]["source_digest"]
            for item in q["boq_lines"]
        )
        assert q["design"]["rtk_grid_provenance"]["grid_accuracy_verified"] is False
        for flag in (
            "field_owner_verified",
            "quote_verified",
            "survey_accuracy_verified",
            "local_compliance_evaluated",
            "execution_authorized",
            "included_in_feasibility",
            "included_in_lifecycle",
        ):
            assert q[flag] is False
        assert "survey_csv" not in q
        digests.append(q["quote_digest"])
    assert digests[0] != digests[1]


def test_incomplete_coverage_withholds_price(client):
    http, _ = client
    response = http.post(URL, json=_payload(partial=True))
    assert response.status_code == 200
    q = response.json()["earthworks_cost_scenario"]
    assert q["status"] == "not_evaluated"
    assert q["design"]["coverage"]["unmeasured_area_m2"] == pytest.approx(10000)
    assert "boq_lines" not in q
    assert "quoted_cost" not in q


@pytest.mark.parametrize(
    ("profile", "priced", "zero"),
    [
        ("cut", ["EW-CUT"], ["EW-FILL"]),
        ("fill", ["EW-FILL"], ["EW-CUT"]),
        ("grade", [], ["EW-CUT", "EW-FILL"]),
    ],
)
def test_one_sided_design_is_quoted_with_a_two_rate_card(client, profile, priced, zero):
    """The caller cannot know the cut/fill mix before the engine computes it."""
    http, _ = client
    response = http.post(URL, json=_payload(profile=profile))
    assert response.status_code == 200, response.text
    q = response.json()["earthworks_cost_scenario"]
    assert q["status"] == "estimated"
    assert [line["item_code"] for line in q["boq_lines"]] == priced
    assert q["rates_for_zero_quantities"] == zero
    assert sorted(q["design"]["quantities_omitted_zero"]) == zero
    expected = {"EW-CUT": 2.0, "EW-FILL": 3.0}
    assert q["quoted_cost"] == pytest.approx(
        # Pivot A sits 1 m off the plane over all 50 ha: 500000 m3 of one-sided work.
        sum(500000 * expected[code] for code in priced)
    )


@pytest.mark.parametrize(
    ("profile", "card"),
    [
        # cut-only: the zero-volume fill rate is per hectare, not per m3
        ("cut", "fill_per_ha"),
        # on-grade: a two-rate card (the scenario's limit) whose rates are both for
        # fill, at different prices, and fill is zero volume
        ("grade", "duplicate_fill"),
    ],
)
def test_an_invalid_rate_for_zero_volume_work_is_still_refused(client, profile, card):
    """Setting aside zero-volume rates must not skip validating them."""
    http, _ = client
    p = _payload(profile=profile)
    rates = p["earthworks_cost_scenario"]["unit_rates"]
    if card == "fill_per_ha":
        rates[1]["unit"] = "ha"
    else:
        assert [rate["item_code"] for rate in rates] == ["EW-CUT", "EW-FILL"]
        rates[0] = dict(rates[1], unit_price=9.0, source_ref="second synthetic fill rate")
    assert http.post(URL, json=p).status_code == 422


def test_a_rate_for_work_the_engine_never_reports_is_still_refused(client):
    """Two rates (the scenario's limit), so the 422 is the quote's, not the schema's: the
    unknown code takes the place of the zero-volume fill rate and must not be set aside."""
    http, _ = client
    p = _payload(profile="cut")
    rates = p["earthworks_cost_scenario"]["unit_rates"]
    assert [rate["item_code"] for rate in rates] == ["EW-CUT", "EW-FILL"]
    rates[1] = {
        "item_code": "EW-UNKNOWN",
        "unit": "m3",
        "unit_price": 1.0,
        "service_life_years": 20,
        "source_ref": "synthetic unknown rate",
    }
    assert http.post(URL, json=p).status_code == 422


@pytest.mark.parametrize("bad", ["rate", "unit", "datum", "grid", "override"])
def test_invalid_quote_refused(client, bad):
    http, _ = client
    p = _payload()
    q = p["earthworks_cost_scenario"]
    if bad == "rate":
        q["unit_rates"].pop()
    elif bad == "unit":
        q["unit_rates"][0]["unit"] = "ha"
    elif bad == "datum":
        q["plane"]["vertical_datum"] = "other-datum"
    elif bad == "grid":
        q["cell_size_m"] = 0.1
    else:
        q["quoted_cost"] = 0
    assert http.post(URL, json=p).status_code == 422


def test_viewer_cannot_request_design_quote(client):
    http, app = client
    user = main.UserSchema(
        user_id=str(uuid4()),
        tenant_id=str(uuid4()),
        role=main.UserRole.VIEWER,
        name_ar="synthetic viewer",
    )
    app.dependency_overrides[main.get_current_user] = lambda: user
    assert http.post(URL, json=_payload()).status_code == 403


def _design(partial=False):
    survey = _payload(partial=partial)["earthworks_cost_scenario"]
    for key in ("outer", "boundary_crs", "currency", "unit_rates"):
        del survey[key]
    return {"levelling_design": {**survey, "field_id": "pivot-a"}}


@pytest.fixture
def field_snapshot(client, monkeypatch):
    """The database boundary is a stub. The HTTP handler and both engines are real."""
    import json
    from contextlib import asynccontextmanager

    polygon = _payload()["earthworks_cost_scenario"]["outer"]
    row = {
        "farm_id": "farm-a",
        "geometry_version": 7,
        "projected": json.dumps({"type": "Polygon", "coordinates": [polygon + [polygon[0]]]}),
    }
    reads = []

    @asynccontextmanager
    async def scoped(user, *, read_only):
        assert read_only

        class Connection:
            async def fetchval(self, sql):
                return True

            async def fetch(self, sql, tenant_id, user_id):
                assert "farm_access_grants" in sql and tenant_id == str(user.tenant_id)
                assert user_id == str(user.user_id)
                return [{"farm_id": "farm-a"}]

            async def fetchrow(self, sql, tenant_id, field_id, srid, all_farms, granted):
                assert tenant_id == str(user.tenant_id)
                assert "tenant_id = $1::uuid" in sql and "field_id = $2" in sql
                assert "farm_id = ANY($5::text[])" in sql
                assert all_farms == (user.role == main.UserRole.OWNER)
                if not all_farms:
                    assert granted == ["farm-a"]
                assert "ST_Transform" in sql and "ST_GeomFromGeoJSON" in sql
                assert srid == 32638
                reads.append(field_id)
                # Deliberately return ungranted rows to exercise the application check.
                return row if field_id == "pivot-a" else None

        yield Connection()

    monkeypatch.setattr(economics.platform_runtime, "tenant_connection", scoped)
    monkeypatch.setattr(economics.farm_scope, "_present", False)
    return row, reads


@pytest.mark.parametrize("farm_id,expected", [("farm-a", 200), ("other", 404), (None, 404)])
def test_levelling_requires_actual_grant_even_before_switch(
    client, field_snapshot, monkeypatch, farm_id, expected
):
    http, app = client
    row, _ = field_snapshot
    row["farm_id"] = farm_id
    monkeypatch.delenv("SAHOOL_FARM_SCOPE_ENFORCE", raising=False)
    user = main.UserSchema(
        user_id=str(uuid4()), tenant_id=str(uuid4()), role=main.UserRole.MANAGER, name_ar="manager"
    )
    app.dependency_overrides[main.get_current_user] = lambda: user
    response = http.post(URL, json=_design())
    assert response.status_code == expected, response.text


def test_levelling_uses_current_field_without_prices_or_fake_yield(client, field_snapshot):
    http, _ = client
    row, reads = field_snapshot
    p = _design()
    design = p["levelling_design"]
    design.update(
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
    response = http.post(URL, json=p)
    assert response.status_code == 200, response.text
    result = response.json()
    assert reads == ["pivot-a"]
    assert result["field_id"] == "pivot-a" and result["geometry_version"] == 7
    assert result["review_only"] is True and result["execution_authorized"] is False
    assert result["survey_accuracy_verified"] is False and result["input_basis"] == "synthetic"
    assert "survey_csv" not in response.text and "quoted_cost" not in result
    assert result["status"] == "complete"
    q = result["design"]
    assert q["coverage"]["measured_area_m2"] == 500000
    assert q["cut"]["volume_m3"] == q["fill"]["volume_m3"] == 250000
    assert q["topsoil"]["strip_volume_m3"] == q["topsoil"]["respread_volume_m3"] == 50000
    assert q["cut_loose_volume_m3"] == pytest.approx(275000)
    assert q["fill_bank_volume_required_m3"] == pytest.approx(312500)
    assert len(q["costing_quantity_items"]) == 4
    section = q["sections"]
    assert section["longitudinal"][0]["existing_m"] == 101
    assert section["longitudinal"][-1]["existing_m"] == 99
    assert len(section["transverse"]) == 10
    assert section["transverse"][0]["samples"][0]["inside_boundary"] is False
    assert result["design_digest"] == http.post(URL, json=p).json()["design_digest"]
    row["geometry_version"] += 1
    assert result["design_digest"] != http.post(URL, json=p).json()["design_digest"]
    design["expected_geometry_version"] = 7
    assert http.post(URL, json=p).status_code == 409


def test_levelling_partial_survey_is_never_an_export(client, field_snapshot):
    http, _ = client
    response = http.post(URL, json=_design(partial=True))
    assert response.status_code == 200
    result = response.json()
    assert result["status"] == "partial_coverage"
    assert result["design"]["coverage"]["unmeasured_area_m2"] == 10000
    assert "quantities" not in result["design"]
    assert "costing_quantity_items" not in result["design"]


def test_levelling_no_supported_cells_is_not_a_zero_volume(client, field_snapshot):
    http, _ = client
    p = _design()
    p["levelling_design"]["min_points_per_cell"] = 2
    response = http.post(URL, json=p)
    assert response.status_code == 422
    assert "volume_m3" not in response.text


def test_levelling_no_field_or_missing_boundary_fails_closed(client, field_snapshot):
    http, _ = client
    row, _ = field_snapshot
    p = _design()
    p["levelling_design"]["field_id"] = "elsewhere"
    assert http.post(URL, json=p).status_code == 404
    row["projected"] = None
    assert http.post(URL, json=_design()).status_code == 422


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
    ],
)
def test_levelling_rejects_bad_design_without_echoing_survey(client, field_snapshot, bad):
    http, _ = client
    p = _design()
    design = p["levelling_design"]
    if bad == "partial_override":
        design["accept_partial_coverage"] = True
    elif bad == "mixed":
        p.update(area_ha=50, yield_t_per_ha=4, price_per_t=300)
    elif bad == "degrees":
        design["plane"]["crs"] = "EPSG:4326"
    elif bad == "datum":
        design["plane"]["vertical_datum"] = "unrelated"
    elif bad == "off_field":
        design["survey_csv"] = _payload("B")["earthworks_cost_scenario"]["survey_csv"]
    elif bad == "excess":
        design["section"] = {
            "start": [500050, 1700050],
            "end": [500950, 1700050],
            "interval_m": 0.1,
            "half_width_m": 200,
        }
    elif bad == "topsoil":
        design["topsoil_strip_depth_m"] = 0.1
    elif bad == "csv":
        design["survey_csv"] += "invalid\n"
    else:
        design[bad] = "untrusted"
    response = http.post(URL, json=p)
    assert response.status_code == 422
    assert "BASE-A" not in response.text


def test_levelling_permission_before_geometry_read(client, field_snapshot):
    http, app = client
    _, reads = field_snapshot
    user = main.UserSchema(
        user_id=str(uuid4()), tenant_id=str(uuid4()), role=main.UserRole.VIEWER, name_ar="viewer"
    )
    app.dependency_overrides[main.get_current_user] = lambda: user
    assert http.post(URL, json=_design()).status_code == 403
    assert not reads
