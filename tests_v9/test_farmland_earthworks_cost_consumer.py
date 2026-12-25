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


@pytest.mark.parametrize("pivot", ["A", "B"])
def test_a_misspelled_scenario_is_named_and_the_budget_still_answers(client, pivot):
    http, _ = client
    body = _payload(pivot)
    body["earthwork_cost_scenario"] = body.pop("earthworks_cost_scenario")
    answer = http.post(URL, json=body)
    assert answer.status_code == 200
    assert "earthworks_cost_scenario" not in answer.json()
    assert answer.json()["ignored_request_keys"] == ["earthwork_cost_scenario"]


def test_a_request_the_server_reads_whole_carries_no_notice(client):
    http, _ = client
    whole = _payload()
    budget = {k: whole[k] for k in ("area_ha", "yield_t_per_ha", "price_per_t", "total_cost")}
    for body in (whole, budget, budget | {"include_feasibility_digest": True}):
        answer = http.post(URL, json=body)
        assert answer.status_code == 200
        assert "ignored_request_keys" not in answer.json()


def test_an_unread_key_does_not_break_a_pinned_estimate(client):
    http, _ = client
    body = {"area_ha": 50, "yield_t_per_ha": 4, "price_per_t": 300, "total_cost": 10000}
    pin = http.post(URL, json=body | {"include_feasibility_digest": True}).json()
    again = http.post(
        URL, json=body | {"app": "old", "expected_feasibility_digest": pin["feasibility_digest"]}
    )
    assert again.status_code == 200
    assert again.json() == pin | {"ignored_request_keys": ["app"]}


def test_the_notice_repeats_names_only_and_only_plain_ones(client):
    http, _ = client
    body = {"area_ha": 50, "yield_t_per_ha": 4, "price_per_t": 300}
    row = "A-0-0,500050,1700050,101.0,EPSG:32638"  # a mark of a survey sent as a name
    odd = {row: "secret value", "n" * 200: 1, "zone": "secret value"}
    answer = http.post(URL, json=body | odd)
    assert answer.status_code == 200
    assert answer.json()["ignored_request_keys"] == ["zone", "…"]
    assert "secret value" not in answer.text and "500050" not in answer.text
    names = ["k" + c + d for c in "abcdef" for d in "abcdef"]
    many = http.post(URL, json=body | dict.fromkeys(reversed(names), 1))
    assert many.json()["ignored_request_keys"] == names[:20] + ["…"], "whatever order they came in"


@pytest.mark.parametrize("empty", [None, 0, False, "", [], {}])
def test_an_unread_name_is_told_whatever_it_holds(client, empty):
    http, _ = client
    body = {"area_ha": 50, "yield_t_per_ha": 4, "price_per_t": 300, "earthwork_cost": empty}
    assert http.post(URL, json=body).json()["ignored_request_keys"] == ["earthwork_cost"]


@pytest.mark.parametrize(
    "name", ["\\ud800", "zone\\ud800", "a\\udfff", "a\\u0000b", "a\\nb", "\\u202eabc", ""]
)
def test_a_name_that_cannot_be_shown_is_counted_and_not_repeated(client, name):
    http, _ = client
    body = '{"area_ha":50,"yield_t_per_ha":4,"price_per_t":300,"مساحة":1,"NAME":1}'.replace(
        "NAME", name
    )
    answer = http.post(URL, content=body.encode(), headers={"content-type": "application/json"})
    assert answer.status_code == 200
    assert answer.json()["ignored_request_keys"] == ["مساحة", "…"]


@pytest.mark.parametrize(
    "interval, half_width, accepted",
    [(1, 2.5, False), (0.5, 0.5, False), (2, 9, False), (10, 100, True)],
)
def test_a_section_asks_for_no_more_samples_than_its_limit(interval, half_width, accepted):
    from api.feasibility_models import SectionLine
    from pydantic import ValidationError

    line = {
        "start": [500050.0, 1700050.0],
        "end": [500950.0, 1700050.0],
        "interval_m": float(interval),
        "half_width_m": float(half_width),
    }
    if accepted:
        assert SectionLine(**line).interval_m == interval
    else:
        with pytest.raises(ValidationError, match="excessive section"):
            SectionLine(**line)
