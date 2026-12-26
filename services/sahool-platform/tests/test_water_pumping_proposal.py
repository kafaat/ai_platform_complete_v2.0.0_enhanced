"""Owner-approved stress-recovery proposal. No decision or device writes."""

from datetime import date

import pytest
from api.water_decision_bridge import build_candidate

PROFILE = dict(
    tenant_id="t",
    field_id="f",
    season_id="s",
    field_version="42",
    approved_field_version="42",
    calibration_id="c",
    efficiency_pct=80,
    area_ha=2,
    maintenance_since_calibration=False,
    allocation_remaining_m3=600,
    source_remaining_m3=550,
    total_dynamic_head_m=60,
    wire_to_water_efficiency=0.75,
    tariff_per_kwh=0.1,
    currency="USD",
    season_pumped_m3=1000,
)
ENTRY = dict(
    applied_water_status="recorded",
    confidence=0.9,
    deficit_mm=20,
    depletion_mm=60,
    taw_mm=100,
    raw_mm=40,
)


def candidate(profile=None, entry=ENTRY):
    kwargs = {} if profile is None else {"pumping_profile": profile}
    return build_candidate(
        tenant_id="t",
        field_id="f",
        season_id="s",
        ledger_date=date(2026, 12, 26),
        entry=entry,
        policy_version="v1",
        **kwargs,
    )[2]


def proposal(**updates):
    return candidate({**PROFILE, **updates})["decision_value"]["pumping_proposal"]


def test_recovery_is_net_and_reservation_pumped_once():
    baseline = candidate()
    assert "pumping_proposal" not in baseline["decision_value"]
    current = candidate(PROFILE)
    assert current["decision_id"] != baseline["decision_id"]
    assert current == candidate(PROFILE)
    value = current["decision_value"]
    assert value["recommended_irrigation_mm"] == 20
    assert value["requires_human_review"] is True
    p = value["pumping_proposal"]
    assert p["strategy"] == "stress_recovery"
    assert p["net_irrigation_mm"] == 20 and p["gross_irrigation_mm"] == 25
    assert p["gross_volume_m3"] == p["reservation_m3"] == 500
    assert p["energy_kwh"] == pytest.approx(109)
    assert p["season_cost_after"] == pytest.approx(32.7)
    assert p["review_only"] is True
    assert candidate({**PROFILE, "field_version": "43"})["decision_id"] != current["decision_id"]


@pytest.mark.parametrize(
    "change",
    [
        {"tenant_id": "other"},
        {"field_id": "other"},
        {"season_id": "other"},
        {"approved_field_version": "1"},
        {"maintenance_since_calibration": True},
        {"maintenance_since_calibration": None},
        {"calibration_id": ""},
        {"efficiency_pct": True},
        {"efficiency_pct": "80"},
        {"efficiency_pct": 19.99},
        {"efficiency_pct": 101},
        {"efficiency_pct": float("nan")},
        {"area_ha": float("inf")},
        {"area_ha": 0},
    ],
)
def test_unproven_pumping_is_not_an_order(change):
    p = proposal(**change)
    assert p["reservation_m3"] is None and p["gross_irrigation_mm"] is None
    assert p["blockers"]


@pytest.mark.parametrize("cap", ["allocation_remaining_m3", "source_remaining_m3"])
@pytest.mark.parametrize("value", [499.999, None, False, float("inf")])
def test_independent_caps_require_entire_gross(cap, value):
    p = proposal(**{cap: value})
    assert p["gross_volume_m3"] == 500 and p["reservation_m3"] is None
    assert cap in p["blockers"]


@pytest.mark.parametrize("cap", ["allocation_remaining_m3", "source_remaining_m3"])
def test_caps_use_unrounded_volume_in_both_rounding_directions(cap):
    # At 90% the displayed depth understates demand. The apparent fit must fail.
    low = proposal(efficiency_pct=90, **{cap: 444.44444})
    assert low["gross_irrigation_mm"] == 22.222222
    assert low["gross_volume_m3"] == 40000 / 90
    assert low["reservation_m3"] is None and low["blockers"] == [cap]

    # At 85% the displayed depth overstates demand. A sufficient cap must pass.
    high = proposal(efficiency_pct=85, **{cap: 470.588236})
    assert high["gross_irrigation_mm"] == 23.529412
    assert high["gross_volume_m3"] == high["reservation_m3"] == 40000 / 85
    assert not high["blockers"]


@pytest.mark.parametrize(
    "entry",
    [
        {**ENTRY, "applied_water_status": "unrecorded"},
        {**ENTRY, "depletion_mm": 40},
        {**ENTRY, "deficit_mm": 30},
    ],
)
def test_unproven_net_is_never_pumped(entry):
    p = candidate(PROFILE, entry)["decision_value"]["pumping_proposal"]
    assert p["gross_irrigation_mm"] is None and p["reservation_m3"] is None


def test_no_depth_proxy_or_invented_tariff():
    p = proposal(total_dynamic_head_m=None, well_depth_m=100)
    assert p["energy_kwh"] is None and p["season_cost_after"] is None
    assert proposal(currency=None)["season_cost_after"] is None
    assert proposal(tariff_per_kwh=-1)["season_cost_after"] is None
    assert proposal(season_pumped_m3=None)["season_cost_after"] is None


def test_pumping_preview_pg():
    """Private loopback test only. Fixtures shadow both source tables for this connection."""
    import asyncio
    import os

    port = os.environ.get("WATER_PREVIEW_TEST_PORT")
    if not port:
        pytest.skip("isolated PostgreSQL port not supplied")
    import asyncpg
    from api.water_decision_bridge import preview_pumping_candidate

    async def run():
        conn = await asyncpg.connect(
            host="127.0.0.1", user="sahool_user", database="postgres", port=int(port)
        )
        try:
            await conn.execute("""
                CREATE TEMP TABLE fields(tenant_id uuid, field_id text, farm_id text,
                    area_ha numeric, irrigation_efficiency_pct numeric);
                CREATE TEMP TABLE farm_operation_ledger(tenant_id uuid, field_id text,
                    farm_id text, operation_type text, status text, operation_date date);
            """)
            tenant = "00000000-0000-0000-0000-000000000001"
            version = await conn.fetchval(
                "INSERT INTO fields VALUES($1,'f','farm',2,80) RETURNING xmin::text", tenant
            )
            approval = {
                **PROFILE,
                "tenant_id": tenant,
                "approved_field_version": version,
                "calibrated_on": date(2026, 12, 20),
                "efficiency_pct": 100,
                "area_ha": 1,
            }

            async def read():
                value = await preview_pumping_candidate(
                    conn,
                    tenant_id=tenant,
                    field_id="f",
                    season_id="s",
                    ledger_date=date(2026, 12, 26),
                    entry=ENTRY,
                    policy_version="v1",
                    approval=approval,
                )
                return value["decision_value"]["pumping_proposal"]

            assert (await read())["reservation_m3"] == 500
            await conn.execute("UPDATE fields SET irrigation_efficiency_pct=90")
            assert "calibration_not_current" in (await read())["blockers"]
            approval["approved_field_version"] = await conn.fetchval(
                "SELECT xmin::text FROM fields"
            )
            await conn.execute(
                "INSERT INTO farm_operation_ledger VALUES "
                "($1,'other','farm','maintenance','completed','2026-12-24')",
                tenant,
            )
            assert (await read())["reservation_m3"] == 40000 / 90
            approval["source_remaining_m3"] = 444.44444
            assert (await read())["blockers"] == ["source_remaining_m3"]
            approval["source_remaining_m3"] = PROFILE["source_remaining_m3"]
            await conn.execute(
                "INSERT INTO farm_operation_ledger VALUES "
                "($1,'f','farm','maintenance','completed','2026-12-24')",
                tenant,
            )
            assert "maintenance_clearance_missing" in (await read())["blockers"]
            assert (await read())["reservation_m3"] is None
        finally:
            await conn.close()

    asyncio.run(run())


def test_farm180_two_pivots_share_one_source_without_booking():
    """Synthetic 180 ha. Only A and C request a dose in this review."""
    areas = {"A": 50, "B": 40, "C": 50, "D": 20, "E": 20}
    assert sum(areas.values()) == 180
    source = 7500
    for field in ("A", "C"):
        snapshot = {
            **PROFILE,
            "field_id": field,
            "area_ha": areas[field],
            "calibration_id": f"synthetic-{field}",
            "source_remaining_m3": source,
            "allocation_remaining_m3": 3750,
        }
        decision = build_candidate(
            tenant_id="t",
            field_id=field,
            season_id="s",
            ledger_date=date(2026, 12, 26),
            entry={**ENTRY, "depletion_mm": 13.5, "raw_mm": 7.5, "taw_mm": 15, "deficit_mm": 6},
            policy_version="farm180.preview",
            pumping_profile=snapshot,
        )[2]["decision_value"]
        p = decision["pumping_proposal"]
        assert decision["requires_human_review"] and p["review_only"]
        assert p["net_irrigation_mm"] == 6 and p["gross_irrigation_mm"] == 7.5
        assert p["reservation_m3"] == p["gross_volume_m3"] == 3750
        source -= p["reservation_m3"]
    assert source == 0
