"""Owner inputs are opt-in, permission scoped and never silently replaced by manual assays."""

from contextlib import asynccontextmanager
from types import SimpleNamespace
from unittest.mock import AsyncMock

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
    )

    @asynccontextmanager
    async def scoped(user, *, read_only, consistent_snapshot):
        assert read_only and consistent_snapshot and user is actor
        ctx.reads.append("transaction")
        yield SimpleNamespace(fetch=AsyncMock(return_value=ctx.rows))

    async def assays(conn, *, field_id, tenant_id, include_legacy):
        assert (field_id, tenant_id) == ("f", "tenant")
        if hasattr(ctx, "lab_rows"):
            return evidence.lab_store.ece_evidence_from_candidates(
                ctx.lab_rows, include_legacy=include_legacy
            )
        ctx.reads.append("lab")
        return ctx.lab

    async def water(conn, field_id, now):
        assert field_id == "f" and now.utcoffset() is not None
        ctx.reads.append("water")
        return ctx.water

    monkeypatch.setattr(evidence.platform_runtime, "tenant_connection", scoped)
    monkeypatch.setattr(evidence.lab_store, "soil_ece_evidence", assays)
    monkeypatch.setattr(evidence, "read_water", water)
    app = FastAPI()
    app.include_router(router)
    app.dependency_overrides[evidence.platform_runtime.get_current_user] = lambda: actor
    with TestClient(app) as client:

        def post(data, code=200):
            result = client.post("/api/v1/crop-suitability", json=data)
            assert result.status_code == code, result.text[:350]
            return result.json()

        ctx.post = post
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
    assert owner.reads == ["transaction", "lab", "water"]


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
def test_access_denials_precede_any_assay_read(owner, problem):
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
    assert "water" not in owner.reads and "lab" not in owner.reads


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


def test_store_failure_never_falls_back_to_client_values(owner, monkeypatch):
    from api.routers import crop_suitability as evidence

    monkeypatch.setattr(evidence, "read_water", AsyncMock(side_effect=TimeoutError()))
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
