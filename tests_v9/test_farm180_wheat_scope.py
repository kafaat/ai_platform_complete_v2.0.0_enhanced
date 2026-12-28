import os
import uuid
from datetime import UTC, datetime, timedelta

import pytest
from sahool_platform_path import ensure_platform_path

ensure_platform_path()

pytestmark = pytest.mark.integration

if os.getenv("FARM180_WHEAT_CERTIFICATION_REQUIRED") == "1" and not os.getenv("TEST_DATABASE_URL"):
    raise RuntimeError("Farm180 wheat certification requires TEST_DATABASE_URL")


def sample():
    from api.gis_geometry_guard import guard_field_geometry

    geometry = dict(
        type="Polygon",
        coordinates=[[[44, 15], [44.001, 15], [44.001, 15.002], [44, 15.002], [44, 15]]],
    )
    area = guard_field_geometry(geometry, repair=False).area_ha
    ids = dict(tenant_id="t", field_id="f")
    proof = dict(**ids, verified=True, verified_at="2026-03-01T00:00:00Z", survey_id="s")
    return dict(
        **ids,
        seasons=[
            dict(
                **ids,
                status="active",
                crops=["wheat"],
                season_id="w",
                cultivar="test",
                sowing_date="2026-01-01",
            )
        ],
        survey=dict(
            **proof,
            source="survey",
            area_ha=area,
            zones=[dict(zone_id="z", area_ha=area)],
            geometry=geometry,
        ),
        devices=[
            dict(**proof, device_id=k, role=k, crs="EPSG:4326", lat=15.001, lon=44.0003, height_m=1)
            for k in ("meter", "probe")
        ],
    )


@pytest.mark.parametrize(
    "bad",
    [
        "tenant",
        "device",
        "season",
        "source",
        "foreign_zone",
        "area",
        "device_zone",
        "zone",
        "point",
        "date",
        "meter",
        "cultivar",
        "survey",
    ],
)
def test_snapshot(bad):
    from scripts.farmland.wheat_snapshot import review

    data = sample()
    now = datetime(2026, 3, 2, tzinfo=UTC)
    assert review(data, "t", "f", now)["survey"] == data["survey"]
    if bad == "tenant":
        data["tenant_id"] = "other"
    if bad == "device":
        data["devices"][0]["field_id"] = "other"
    if bad == "season":
        data["seasons"] *= 2
    if bad == "source":
        data["survey"]["source"] = "drawing"
    if bad == "foreign_zone":
        data["survey"]["zones"][0]["tenant_id"] = "foreign"
    if bad == "area":
        data["survey"]["area_ha"] = data["survey"]["zones"][0]["area_ha"] = 100
    if bad == "device_zone":
        data["devices"][0]["zone_id"] = "foreign"
    if bad == "zone":
        data["survey"]["zones"][0]["area_ha"] = 1
    if bad == "point":
        data["devices"][1]["lon"] = 5
    if bad == "date":
        data["devices"][1]["verified_at"] = "2026-05-01T00:00:00Z"
    if bad == "meter":
        data["devices"].pop(0)
    if bad == "cultivar":
        data["seasons"][0]["cultivar"] = ""
    if bad == "survey":
        data["devices"][1]["survey_id"] = "old"
    assert review(data, "t", "f", now) is None


@pytest.mark.skipif(not os.getenv("TEST_DATABASE_URL"), reason="requires PostgreSQL")
async def test_bbch_scope_live(monkeypatch):
    from contextlib import asynccontextmanager
    from types import SimpleNamespace

    import asyncpg
    from api.routers import phenology as ph

    tenant = uuid.uuid4()
    now = datetime.now(UTC)
    live = None

    async def session():
        nonlocal live
        if live is None:
            live = await asyncpg.connect(os.environ["TEST_DATABASE_URL"])
        return live

    c = await session()

    @asynccontextmanager
    async def connection(user):
        yield await session()

    async def weather(*args, **kwargs):
        return {"accumulated_gdd": 300, "accumulated_gdd_through": now.date().isoformat()}

    monkeypatch.setattr(ph, "tenant_connection", connection)
    monkeypatch.setattr(ph, "_season_thermal_time", weather)
    user = SimpleNamespace(tenant_id=tenant, farm_scope_loaded=False)
    try:
        await c.execute("""CREATE TEMP TABLE fields(tenant_id uuid,field_id text,crop text,lat float,lon float);
        CREATE TEMP TABLE seasons(tenant_id uuid,field_id text,season_id text,crops jsonb,cultivar text,sowing_date date,season_end date,status text,created_at timestamptz DEFAULT clock_timestamp());
        CREATE TEMP TABLE phenology_observations(tenant_id uuid,field_id text,season_id text,crop_id text,cultivar_id text,observation_id text,stage text,source text,observed_at timestamptz,created_at timestamptz,evidence_digest text)""")
        await c.execute("INSERT INTO fields VALUES($1,'f','wheat',1,1)", tenant)
        await c.execute(
            """INSERT INTO seasons VALUES($1,'f','s','["wheat"]','cv',$2,NULL,'active')""",
            tenant,
            now.date() - timedelta(days=30),
        )
        for i, changes in enumerate(
            [
                {},
                {"tenant": uuid.uuid4()},
                {"field": "g"},
                {"season": "z"},
                {"source": "sensor"},
                {"days": -1},
                {"days": 32},
                {"stage": "bbch:88"},
                {"cv": "bad"},
            ]
        ):
            row = dict(
                tenant=tenant,
                field="f",
                season="s",
                cv="cv",
                stage="bbch:65",
                source="field_scout",
                days=1,
            )
            row.update(changes)
            await c.execute(
                "INSERT INTO phenology_observations VALUES($1,$2,$3,'wheat',$4,$5,$6,$7,$8,$9,$10)",
                row["tenant"],
                row["field"],
                row["season"],
                row["cv"],
                str(i),
                row["stage"],
                row["source"],
                now - timedelta(days=row["days"]),
                now,
                "a" * 64,
            )
        out = await ph.field_phenology("f", user)
        assert [o["observation_id"] for o in out["bbch_observations"]] == ["0"]
        assert out["stage_source"] == "gdd"

        async def answers():
            return await ph.field_phenology("f", user), await ph.field_stage_actions("f", user)

        # The first day of the season is the farm's (UTC+3), which begins the evening before in UTC.
        sowing = now.date() - timedelta(days=30)
        await c.execute(
            """UPDATE phenology_observations SET observed_at=($1::date - interval '2 hours')
                AT TIME ZONE 'UTC' WHERE observation_id='0'""",
            sowing,
        )
        assert len((await ph.field_phenology("f", user))["bbch_observations"]) == 1
        await c.execute(
            "UPDATE phenology_observations SET observed_at=observed_at - interval '2 hours'"
            " WHERE observation_id='0'"
        )
        assert (await ph.field_phenology("f", user))["bbch_observations"] == []
        # A harvest later than planned still grows, and /stage-actions says the same stage.
        await c.execute("UPDATE seasons SET season_end=$1", now.date() - timedelta(days=1))
        phenology, actions = await answers()
        assert phenology["available"] and actions["available"]
        assert phenology["current_stage"]["stage"] == actions["current_stage"]
        # A second active season: the newest, on both.
        await c.execute(
            """INSERT INTO seasons(tenant_id,field_id,season_id,crops,sowing_date,status)
               VALUES($1,'f','s2','["wheat"]',NULL,'active')""",
            tenant,
        )
        phenology, actions = await answers()
        assert phenology["season_id"] == "s2" and phenology["bbch_observations"] == []
        assert phenology["reason_ar"] == actions["reason_ar"] == "لا يوجد تاريخ بذار للموسم النشط"
        # A field the row policy hides answers as one that does not exist: its season is not told.
        await c.execute("DELETE FROM fields")
        phenology, _actions = await answers()
        assert not phenology["available"] and phenology["season_id"] is None
    finally:
        await c.close()
