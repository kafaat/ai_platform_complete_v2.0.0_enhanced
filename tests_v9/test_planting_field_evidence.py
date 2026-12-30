"""Owner inputs are opt-in, permission scoped and never silently replaced by manual assays."""

from types import SimpleNamespace

import pytest
from fastapi import FastAPI
from fastapi.testclient import TestClient

from tests_v9.test_planting_scenario import example

pytestmark = pytest.mark.unit


@pytest.fixture
def owner(monkeypatch):
    from api.routers import crop_suitability as evidence
    from api.routers.crop_suitability import router
    from core.canonical_schemas import UserRole, UserSchema

    actor = UserSchema("u", "tenant", UserRole.OWNER, "owner")
    ctx = SimpleNamespace(
        actor=actor,
        rows=[
            dict(
                season_id="s",
                farm_id="farm",
                area_ha=3,
                sowing_date=None,
                irrigation_type=None,
                season_end=None,
            )
        ],
        lab=dict(
            surface_status="complete",
            critical_ece=None,
            ece=dict(
                value=1,
                sampled_on_source="sampled_on",
                sampled_on="2026-01-15",
                result_id="assay",
                depth_from_cm=0,
                depth_to_cm=30,
                zone_id=None,
            ),
        ),
        water=dict(
            status="AVAILABLE",
            values=dict(ecw_ds_m=1, sar=1, boron_mg_l=0.1, chloride_mg_l=25),
            samples=[],
        ),
        reads=[],
        store_error=None,
    )

    # Stored records are values here. The transaction, the SQL and the read order are proven on
    # a real server in test_planting_owner_live_pg.py.
    async def records(scope, user, permissions, now, *, irrigated):
        assert scope.field_id == "f" and user is actor and now.utcoffset() is not None
        if ctx.store_error:
            raise ctx.store_error
        # The owner's scope needs no stored grant, so this asks nothing of the connection.
        await evidence.require_server_farm_scope(None, user)
        row = evidence._admitted(ctx.rows, scope, user, permissions)
        lab = ctx.lab
        if hasattr(ctx, "lab_rows"):
            lab = evidence.lab_store.ece_evidence_from_candidates(ctx.lab_rows, include_legacy=True)
        ctx.reads.append("water" if irrigated else "no water")
        return row, lab, ctx.water if irrigated else None

    monkeypatch.setattr(evidence, "read_owner_records", records)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[evidence.platform_runtime.get_current_user] = lambda: actor
    with TestClient(app) as client:

        def post(data, code=200):
            result = client.post("/api/v1/crop-suitability", json=data)
            assert result.status_code == code, result.text[:350]
            return result.json()

        ctx.post, ctx.client = post, client
        yield ctx


def scoped_example():
    data = example()
    data["owner_scope"] = {"field_id": "f", "season_id": "s"}
    data["scenario"].pop("surface_ece_ds_m")
    for key in ("ecw_ds_m", "sar", "boron_mg_l", "chloride_mg_l"):
        del data["scenario"]["supply"][key]
    data["scenario"]["mix_blocks"] = 2
    return data


def test_manual_does_not_read_and_no_tenant_selector(owner):
    assert "field_evidence" not in owner.post(example())
    owner.post({"ph": 7, "ec_dsm": 1, "owner_scope": {"field_id": "f", "season_id": "s"}}, 422)
    bad = scoped_example()
    bad["owner_scope"]["tenant_id"] = "tenant"
    owner.post(bad, 422)
    assert not owner.reads


def test_owner_measurements_are_separate_from_root_zone(owner):
    data = scoped_example()
    data["ec_dsm"] = 6.4
    out = owner.post(data)
    assert out["field_evidence"]["surface"]["value"] == 1
    assert out["comparison"][0]["relative_yield_salinity_only_pct"] == pytest.approx(97.16)
    assert out["decision"] == "HOLD" and not out["ranked"]
    assert out["comparison_order"] == [0] and out["mix"]
    assert owner.reads == ["water"]


@pytest.mark.parametrize(
    "reason",
    ["missing", "unverified", "other_extract", "old", "conflicting", "date", "zone", "critical"],
)
def test_no_manual_fallback_on_unusable_or_disputed_surface(owner, reason):
    data = scoped_example()
    data["scenario"]["surface_ece_ds_m"] = 0.2
    if reason == "date":
        owner.lab["ece"]["sampled_on_source"] = "sample_created_at"
    elif reason == "zone":
        owner.lab["ece"]["zone_id"] = "one-zone"
    elif reason == "critical":
        owner.lab["critical_ece"] = {"value": 17, "current": False}
    else:
        owner.lab["surface_status"] = reason
        owner.lab["ece"] = None
    out = owner.post(data)
    row = out["comparison"][0]
    assert not out["comparison_order"] and out["mix"] is None
    assert row["status"] == ("CONFLICT" if reason == "conflicting" else "UNKNOWN")
    assert out["field_evidence"]["surface"]["value"] is None


@pytest.mark.parametrize("issue", ["area", "water", "supply", "surface", "hazard", "season"])
def test_conflicts_and_source_gate_precede_cost_or_mix(owner, issue):
    data = scoped_example()
    if issue == "area":
        owner.rows[0]["area_ha"] = 0.5
    elif issue == "water":
        data["scenario"]["supply"]["sar"] = 0
    elif issue == "surface":
        data["scenario"]["surface_ece_ds_m"] = 0
    elif issue == "supply":
        owner.water["status"] = "UNKNOWN"
        data["scenario"]["supply"]["sar"] = 0
    elif issue == "season":
        owner.rows[0]["irrigation_type"] = "rainfed"
    else:
        owner.water["status"] = "BLOCKED"
    out = owner.post(data)
    assert out["mix"] is None and not out["comparison_order"]
    row = out["comparison"][0]
    assert row["status"] == ("UNKNOWN" if issue in {"supply", "hazard"} else "CONFLICT")
    assert row["economics"] is None


@pytest.mark.parametrize("problem", ["absent", "wrong", "ambiguous", "forbidden", "no_grant"])
def test_access_denials_show_nothing(owner, problem):
    from core.canonical_schemas import UserRole

    if problem == "absent":
        owner.rows.clear()
    elif problem == "wrong":
        owner.rows[0]["season_id"] = "other"
    elif problem == "ambiguous":
        owner.rows.append(dict(owner.rows[0]))
    elif problem == "forbidden":
        owner.actor.role = UserRole.PLATFORM_ADMIN
    elif problem == "no_grant":
        owner.actor.role = UserRole.MANAGER
        owner.actor.farm_scope_loaded = True
    owner.post(scoped_example(), 403 if problem == "forbidden" else 404)
    assert not owner.reads


def test_rainfed_does_not_load_water(owner):
    data = scoped_example()
    data["irrigated"] = False
    data["scenario"].pop("supply")
    data["scenario"].pop("mix_blocks")
    out = owner.post(data)
    assert "water" not in out["field_evidence"] and "water" not in owner.reads


@pytest.mark.parametrize("season,field", [("  بعلي ", None), (" ", "rainfed")])
def test_owner_normalized_water_system(owner, season, field):
    owner.rows[0].update(irrigation_type=season, field_irrigation=field)
    out = owner.post(scoped_example())
    assert out["field_evidence"]["irrigation_type"] == "rainfed"
    assert out["comparison"][0]["conflicts"] == ["owner_season"]
    assert out["mix"] is None


def test_mix_roundoff_is_not_a_chemical_conflict(owner):
    data = scoped_example()
    data["scenario"]["supply"]["boron_mg_l"] = 0.5
    owner.water["values"]["boron_mg_l"] = 0.25 * 0.2 + 0.75 * 0.6
    assert owner.post(data)["comparison_order"] == [0]
    data["scenario"]["supply"]["boron_mg_l"] = 0.50001
    assert not owner.post(data)["comparison_order"]


def test_season_must_cover_the_full_crop_duration(owner):
    from datetime import date, timedelta

    from core.season_phenology import crop_kc_profile

    data = scoped_example()
    start = date.fromisoformat(data["scenario"]["start_date"])
    n = crop_kc_profile("wheat").total_season_days
    owner.rows[0]["season_end"] = start + timedelta(days=n - 2)
    assert owner.post(data)["comparison"][0]["conflicts"] == ["owner_season"]
    owner.rows[0]["season_end"] += timedelta(days=1)
    assert owner.post(data)["comparison_order"] == [0]


def test_critical_depth_is_not_misattributed_to_surface(owner):
    owner.lab["critical_ece"] = {
        "result_id": "deep",
        "value": 18,
        "depth_from_cm": 50,
        "depth_to_cm": 90,
    }
    surface = owner.post(scoped_example())["field_evidence"]["surface"]
    assert surface["status"] == "BLOCKED" and surface["value"] is None
    assert surface["result_id"] == "deep" and surface["depth_from_cm"] == 50


def test_store_failure_never_falls_back_to_client_values(owner):
    owner.store_error = TimeoutError()
    data = example()
    data["owner_scope"] = {"field_id": "f", "season_id": "s"}
    assert owner.post(data, 503) == {"detail": "planting_evidence_unavailable"}


def test_unresolved_legacy_critical_cannot_qualify_or_be_erased_by_surface(owner):
    from datetime import date, timedelta

    today = date.today()
    surface = dict(
        sampled_on=today,
        sampled_on_source="sampled_on",
        age_days=0,
        evidence_ref="soil_lab_results:current",
        method_code="saturated_paste",
        result={"ec_dsm": 1},
        depth_from_cm=0,
        depth_to_cm=30,
    )
    older = dict(
        sampled_on=today - timedelta(days=1),
        sampled_on_source="sampled_on",
        age_days=1,
        evidence_ref="soil_lab_tests:older",
        method_code=None,
        legacy_status="published",
        result={"ece": 18},
    )
    owner.lab_rows = [surface, older]
    out = owner.post(scoped_example())
    evidence = out["field_evidence"]["surface"]
    assert evidence["status"] == "BLOCKED" and evidence["value"] is None
    assert evidence["test_id"] == "older" and evidence["result_id"] is None
    assert not out["comparison_order"] and not out["mix"]
    owner.lab_rows = [{**older, "result": {"ece": 1}}]
    assert owner.post(scoped_example())["field_evidence"]["surface"]["status"] == "UNKNOWN"


def test_unknown_regime_cannot_establish_rainfed(owner):
    data = scoped_example()
    data["irrigated"] = False
    data["scenario"].pop("supply")
    data["scenario"].pop("mix_blocks")
    for day in data["scenario"]["days"]:
        day["effective_rain_mm"] = 8
    for system in (None, "other"):
        owner.rows[0]["irrigation_type"] = system
        out = owner.post(data)
        assert not out["comparison_order"] and out["comparison"][0]["economics"] is None
        assert "owner_season" in out["comparison"][0]["missing"]
    owner.rows[0]["irrigation_type"] = "بعلي"
    assert owner.post(data)["comparison_order"] == [0]
    assert "water" not in owner.reads


@pytest.mark.parametrize("factor", ["germination", "boron"])
def test_do_not_quote_profit_for_proven_owner_exclusion(owner, factor):
    if factor == "germination":
        owner.lab["ece"]["value"] = 5
    else:
        owner.water["values"]["boron_mg_l"] = 1.5
    out = owner.post(scoped_example())
    row = out["comparison"][0]
    assert row["status"] == "EXCLUDED" and not out["comparison_order"]
    assert row["economics"] is None


def test_sowing_date_other_than_the_stored_one_is_a_conflict(owner):
    from datetime import date, timedelta

    data = scoped_example()
    start = date.fromisoformat(data["scenario"]["start_date"])
    owner.rows[0]["sowing_date"] = start
    assert owner.post(data)["comparison_order"] == [0]
    owner.rows[0]["sowing_date"] = start - timedelta(days=1)
    out = owner.post(data)
    assert out["comparison"][0]["conflicts"] == ["owner_season"] and not out["comparison_order"]


def test_water_is_read_only_with_the_irrigation_permission(owner, monkeypatch):
    from api.routers import crop_suitability as evidence

    monkeypatch.setattr(
        evidence, "has_permission", lambda user, p: p is evidence.Permission.FIELD_VIEW
    )
    owner.post(scoped_example(), 403)
    assert not owner.reads


def test_field_answers_are_never_cached(owner):
    response = owner.client.post("/api/v1/crop-suitability", json=scoped_example())
    assert response.status_code == 200
    assert response.headers["cache-control"] == "private, no-store"


@pytest.mark.parametrize(
    "change,status",
    [
        ({}, "AVAILABLE"),
        ({"sample": {"status": "blocked"}}, "BLOCKED"),
        ({"sample": {"sampled_at": None}}, "UNKNOWN"),
        ({"blend": {"boron_mg_l": None}}, "UNKNOWN"),
        ({"blend": {"chloride_mg_l": -1}}, "UNKNOWN"),
    ],
)
def test_a_blend_never_hides_a_source_verdict_or_a_missing_assay(monkeypatch, change, status):
    import asyncio
    from datetime import UTC, datetime

    from api import irrigation_runtime_orchestrator as owner_reader
    from api.routers.crop_suitability import read_water

    sample = {
        "status": "clear",
        "water_quality_sample_id": "q",
        "sampled_at": "2026-12-01",
        **change.get("sample", {}),
    }
    blend = {
        "ec_ds_m": {"value": 1},
        "sar": {"value": 1},
        "boron_mg_l": 0.1,
        "chloride_mg_l": 25,
        **change.get("blend", {}),
    }

    async def proof(conn, **kwargs):
        # A failed read raises, and no value is rounded before it is judged.
        assert kwargs["raise_on_read_error"] is True and kwargs["round_for_display"] is False
        return {"source_verdicts": [sample], "blend_water_quality": blend}

    monkeypatch.setattr(owner_reader, "_current_salinity_proof", proof)
    assert asyncio.run(read_water(None, "f", datetime.now(UTC)))["status"] == status
