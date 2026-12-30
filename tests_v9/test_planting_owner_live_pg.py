"""Owner evidence on the planting comparison route, with real farm grants and lab workflow."""

import asyncio
from datetime import UTC, datetime, timedelta

import pytest

from tests_v9 import test_decision_advice_receipt_live_pg as live
from tests_v9.test_agronomic_settings_live_pg import farm_of, forget
from tests_v9.test_planting_scenario import example

pytestmark = [pytest.mark.integration, *live.pytestmark]


def test_planting_evidence_is_scoped_to_the_stored_field_farm_and_season(monkeypatch):
    async def run():
        from api.routers import crop_suitability
        from core.canonical_schemas import UserRole, UserSchema

        assays = []
        real_assays = crop_suitability.lab_store.soil_ece_evidence

        async def counted(conn, *, field_id, **rest):
            assays.append(field_id)
            return await real_assays(conn, field_id=field_id, **rest)

        monkeypatch.setattr(crop_suitability.lab_store, "soil_ece_evidence", counted)
        # Account scope comes from the database, even when the optional RLS switch is off.
        monkeypatch.delenv("SAHOOL_FARM_SCOPE_ENFORCE", raising=False)
        async with live._lab_world(monkeypatch) as (w, field, lab):
            farm = await farm_of(w.admin, w.a, w.field, "granted")
            try:
                await w.admin.execute("UPDATE fields SET area_ha=1 WHERE field_id=$1", w.field)
                # Same farm, different field. Only a season bound to this field is valid.
                await w.admin.execute(
                    "UPDATE fields SET farm_id=$2 WHERE field_id=$1", w.field2, farm
                )
                sowing = datetime.now(UTC).date() - timedelta(days=20)
                season = await field.season(sowing_date=sowing.isoformat())
                sample = await lab.sample(ec_dsm=4.8, ec_extraction_method="saturated_paste")

                async def compare(
                    *,
                    field_id=w.field,
                    season_id=season,
                    user="granted",
                    expect=200,
                    start=sowing,
                    surface=1,
                ):
                    w.acting["user"] = UserSchema(
                        user_id=user, tenant_id=w.a, role=UserRole.MANAGER, name_ar="u"
                    )
                    payload = example()
                    payload["scenario"].update(
                        start_date=start.isoformat(), surface_ece_ds_m=surface
                    )
                    payload["owner_scope"] = {"field_id": field_id, "season_id": season_id}
                    assays.clear()
                    r = await w.client.post("/api/v1/crop-suitability", json=payload)
                    assert r.status_code == expect, r.text[:300]
                    # A refused account causes no assay read, not even an unused one.
                    assert assays == ([field_id] if expect == 200 else [])
                    if expect != 200:
                        assert r.json() == {"detail": "active_field_season_unavailable"}
                        return
                    assert "no-store" in r.headers["cache-control"]
                    body = r.json()
                    assert body["decision"] == "HOLD" and body["display_only"]
                    assert body["mix"] is None and not body["comparison_order"]
                    row = body["comparison"][0]
                    assert row["economics"] is None and "owner_water" in row["missing"]
                    assert ("owner_season" in row["conflicts"]) == (start != sowing)
                    return body["field_evidence"], row

                # A user-entered surface value and water analysis do not qualify as owner data.
                before, row = await compare()
                assert before["surface"]["status"] == "UNKNOWN"
                assert before["surface"]["value"] is None and "owner_surface" in row["missing"]
                await lab.review(sample)
                owner, row = await compare()
                assert "owner_surface" in row["conflicts"] and row["status"] == "CONFLICT"
                assert (owner["field_id"], owner["season_id"], owner["area_ha"]) == (
                    w.field,
                    season,
                    1,
                )
                assert owner["surface"]["status"] == "AVAILABLE"
                assert owner["surface"]["value"] == 4.8
                assert owner["water"]["status"] == "UNKNOWN"
                assert all(v is None for v in owner["water"]["values"].values())
                result_id = await w.admin.fetchval(
                    "SELECT result_id::text FROM soil_lab_results WHERE sample_id=$1 AND analyte='ec_dsm'",
                    sample,
                )
                assert result_id and owner["surface"]["result_id"] == result_id
                _, row = await compare(surface=None)
                assert "owner_surface" not in row["conflicts"] and "germination" in row["limits"]
                await compare(start=sowing + timedelta(days=1), surface=4.8)

                await compare(field_id="unknown-field", expect=404)
                await compare(field_id=w.field_b, expect=404)
                await compare(field_id=w.field2, expect=404)
                await compare(season_id="nonexistent", expect=404)
                await compare(user="without-grant", expect=404)
                print(
                    "PASS pending/approved ECe, season mismatch, no water fallback, farm and tenant isolation"
                )
            finally:
                await forget(w.admin, w.a)

    asyncio.run(run())


def test_approved_surface_and_certified_blend_allow_comparison_but_no_decision(monkeypatch):
    """The client omits the surface and all water assays. The field owner supplies them."""

    async def run():
        from api.routers import crop_suitability as planting_field_evidence
        from core.canonical_schemas import UserRole, UserSchema

        from tests_v9.test_h51_field_source_binding_pg import _bind_blend_source

        async with live._lab_world(monkeypatch) as (w, field, lab):
            await farm_of(w.admin, w.a, w.field, "granted")
            try:
                payload = example()
                scenario = payload["scenario"]
                await w.admin.execute("UPDATE fields SET area_ha=1 WHERE field_id=$1", w.field)
                season = await field.season(
                    sowing_date=scenario["start_date"], irrigation_type="drip"
                )
                await lab.approved(ec_dsm=1, ec_extraction_method="saturated_paste")
                measured_at = datetime.now(UTC) - timedelta(hours=4)
                samples = {}
                for ratio in (0.25, 0.75):
                    source = await _bind_blend_source(w.admin, w.a, w.field, measured_at, ratio)
                    sample_id = await w.admin.fetchval(
                        """INSERT INTO irrigation_water_quality_samples
                           (tenant_id,water_source_id,sampled_at,quality,ec_ds_m,sodium_meq_l,
                            calcium_meq_l,magnesium_meq_l,boron_mg_l,chloride_mg_l)
                           VALUES($1,$2,$3,'certified',1,1,1,1,0.1,25) RETURNING id""",
                        w.a,
                        source,
                        measured_at,
                    )
                    samples[source] = str(sample_id)

                # Observe the actual transaction in the last reader, keeping its SQL intact.
                observed = []
                real_water = planting_field_evidence.read_water

                async def observe(conn, field_id, now):
                    observed.append(
                        (
                            await conn.fetchval("SHOW transaction_isolation"),
                            await conn.fetchval("SHOW transaction_read_only"),
                            await conn.fetchval("SELECT current_setting('app.current_tenant')"),
                        )
                    )
                    return await real_water(conn, field_id, now)

                monkeypatch.setattr(planting_field_evidence, "read_water", observe)
                w.acting["user"] = UserSchema(
                    user_id="granted", tenant_id=w.a, role=UserRole.MANAGER, name_ar="u"
                )
                payload["owner_scope"] = {"field_id": w.field, "season_id": season}
                scenario.pop("surface_ece_ds_m")
                for name in ("ecw_ds_m", "sar", "boron_mg_l", "chloride_mg_l"):
                    scenario["supply"].pop(name)

                response = await w.client.post("/api/v1/crop-suitability", json=payload)
                assert response.status_code == 200, response.text[:300]
                assert observed == [("repeatable read", "on", w.a)]
                body = response.json()
                evidence = body["field_evidence"]
                assert evidence["sowing_date"] == "2026-11-01"
                assert evidence["surface"]["status"] == "AVAILABLE"
                assert evidence["surface"]["value"] == 1
                water = evidence["water"]
                assert water["status"] == "AVAILABLE"
                assert water["values"] == {
                    "ecw_ds_m": 1,
                    "sar": 1,
                    "boron_mg_l": 0.1,
                    "chloride_mg_l": 25,
                }
                assert {
                    s["water_source_id"]: s["water_quality_sample_id"] for s in water["samples"]
                } == samples
                assert body["decision"] == "HOLD" and body["display_only"] and not body["ranked"]
                assert body["comparison_order"] == [0]
                assert body["comparison"][0]["status"] == "CONDITIONAL"
                print(
                    "PASS approved ECe and two certified sources, read-only repeatable read, conditional comparison on HOLD"
                )
            finally:
                # The projects cascade to sources, assignments and quality samples in this fresh tenant.
                await w.admin.execute(
                    "DELETE FROM irrigation_projects WHERE tenant_id=$1::uuid", w.a
                )
                await forget(w.admin, w.a)

    asyncio.run(run())
