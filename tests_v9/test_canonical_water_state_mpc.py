import asyncio
import functools
import re
import sys
from contextlib import asynccontextmanager
from datetime import UTC, date, datetime, timedelta
from importlib.util import find_spec
from pathlib import Path

import pytest

# The fixture field's site; the radiation fixture and its year guard read the same values.
_FIELD_LAT = 15.5
_FIELD_ELEVATION_M = 350.0


class Row(dict):
    __getattr__ = dict.__getitem__


class FakeConn:
    def __init__(
        self,
        *,
        ledger=True,
        soil=True,
        ledger_values=None,
        elevation=_FIELD_ELEVATION_M,
        chain=None,
    ):
        self.chain = chain or []
        self.ledger = ledger
        self.soil = soil
        self.ledger_values = ledger_values or {}
        self.elevation = elevation

    async def fetchval(self, sql, *args):
        if "FROM calibration_audit" in sql:
            return None  # no expert activation for this field
        assert "SELECT elevation_m FROM fields" in sql
        return self.elevation

    async def fetch(self, sql, *args):
        assert "rain_source" in sql and "FROM water_ledger" in sql, sql
        return list(self.chain)

    async def fetchrow(self, sql, *args):
        if "SELECT lat, lon, crop FROM fields" in sql:
            return Row(lat=_FIELD_LAT, lon=44.2, crop="maize")
        if "SELECT crops, sowing_date FROM seasons" in sql:
            return Row(crops=["maize"], sowing_date=date.today())
        if "SELECT season_id, sowing_date, crops, cultivar FROM seasons" in sql:
            return Row(season_id="sea-1", sowing_date=date.today(), crops=["maize"], cultivar=None)
        if "FROM water_ledger" in sql:
            return (
                Row(
                    dict(
                        ledger_date=datetime.now(UTC).date(),
                        depletion_mm=20.0,
                        confidence=0.9,
                        et0_mm=5.0,
                        kc=0.4,
                        etc_mm=2.0,
                        rain_mm=0.0,
                    ),
                    **self.ledger_values,
                )
                if self.ledger
                else None
            )
        if "FROM soil_lab_tests" in sql:
            return Row(result={"texture": "loam"}, sampled_on=date.today()) if self.soil else None
        raise AssertionError(sql)


@pytest.fixture
def canonical_patches(monkeypatch):
    import api.canonical_water_state as c

    async def forecast(*args, **kwargs):
        n = kwargs["days"]
        return {
            "source": "weather-engine",
            "days": [
                {
                    "date": (datetime.now(UTC).date() + timedelta(days=i)).isoformat(),
                    "temp_min_c": 18,
                    "temp_max_c": 32,
                    "precipitation_mm": 0,
                    "solar_radiation_mj_m2": 24,
                    "wind_max_ms": 3,
                }
                for i in range(n)
            ],
        }

    async def et0(**kwargs):
        return {"daily_et0_mm": [6.0] * len(kwargs["daily_t_min"])}

    monkeypatch.setattr(c, "get_weather_forecast", forecast)
    monkeypatch.setattr(c, "get_et0_series", et0)

    async def root_zone(*args, **kwargs):
        from api.canonical_root_zone_profile import CanonicalRootZoneProfile

        return CanonicalRootZoneProfile(
            schema_version="canonical_root_zone_profile.v1",
            product_version="root-zone-hydraulics/1.0.0",
            tenant_id="tenant-1",
            field_id="fld-1",
            season_id="sea-1",
            crop="maize",
            root_policy_id="rp-1",
            root_policy_version="maize-roots.v1",
            soil_hydraulic_profile_id="shp-1",
            source_soil_profile_hash="soil-hash",
            generated_at="2026-07-13T00:00:00+00:00",
            effective_at="2026-07-13T00:00:00+00:00",
            root_depth_m=0.6,
            effective_root_zone_m=0.48,
            taw_mm=100.0,
            raw_fraction=0.5,
            raw_mm=50.0,
            root_zone_refill_cap_mm=50.0,
            field_capacity_weighted=0.30,
            wilting_point_weighted=0.12,
            available_water_capacity_weighted=0.18,
            infiltration_mm_h=12.0,
            ksat_mm_h=20.0,
            soil_ec_ds_m=1.2,
            layer_contributions=[],
            evidence={},
            quality_status="verified",
            operational_eligible=True,
            limitations=[],
            profile_digest="c" * 64,
        )

    monkeypatch.setattr(c, "resolve_canonical_root_zone_profile", root_zone)


@pytest.mark.asyncio
async def test_changed_scope_during_daily_weather_prevents_et0(monkeypatch, canonical_patches):
    from unittest.mock import AsyncMock

    from api import canonical_water_state as water_state

    forecast = water_state.get_weather_forecast
    changed = False

    async def changed_during_forecast(*args, **kwargs):
        nonlocal changed
        changed = True
        return await forecast(*args, **kwargs)

    async def weather_scope():
        return "season" if changed else None

    et0 = AsyncMock()
    monkeypatch.setattr(water_state, "get_weather_forecast", changed_during_forecast)
    monkeypatch.setattr(water_state, "get_et0_series", et0)
    result = await water_state.resolve_canonical_water_state(
        FakeConn(), tenant_id="tenant-1", field_id="fld-1", check_weather_scope=weather_scope
    )
    assert result["reason"] == "domain_state_changed_during_evaluation"
    assert result["missing"] == ["season"]
    et0.assert_not_awaited()


@pytest.mark.asyncio
async def test_canonical_state_uses_server_truth_and_digests(monkeypatch, canonical_patches):
    import api.canonical_water_state as water_state

    observed_at = datetime.now(UTC)

    class FixedClock(datetime):
        @classmethod
        def now(cls, tz=None):
            return observed_at.astimezone(tz)

    class ReorderedLedger(FakeConn):
        async def fetchrow(self, sql, *args):
            row = await super().fetchrow(sql, *args)
            return Row(reversed(row.items())) if "FROM water_ledger" in sql else row

    monkeypatch.setattr(water_state, "datetime", FixedClock)

    async def resolve(conn):
        return await water_state.resolve_canonical_water_state(
            conn, tenant_id="tenant-1", field_id="fld-1", horizon_days=3
        )

    out = await resolve(FakeConn())
    reordered = await resolve(ReorderedLedger())
    changed = await resolve(FakeConn(ledger_values={"depletion_mm": 21.0}))
    assert out.operational_eligible is True
    assert out.depletion_mm == 20.0
    assert out.soil_texture == "governed_hydraulic_profile"
    assert len(out.forecast) == 3
    assert len(out.water_state_digest) == 64
    assert len(out.weather_snapshot_digest) == 64
    assert out.water_state_digest == reordered.water_state_digest
    assert out.water_state_digest != changed.water_state_digest
    assert out.weather_snapshot_digest == changed.weather_snapshot_digest


@pytest.mark.parametrize("expert", [True, False])
def test_the_state_rests_on_the_fraction_the_ledger_row_was_computed_with(
    monkeypatch, canonical_patches, expert
):
    """An expert's activation sets the row's threshold; the plan must not go back to the table."""
    import api.canonical_water_state as water_state
    from api.water_ledger_inputs import depletion_fraction

    asked, root_zone = [], water_state.resolve_canonical_root_zone_profile

    async def recorded(*args, **kwargs):
        asked.append(kwargs["raw_fraction"])
        return await root_zone(*args, **kwargs)

    monkeypatch.setattr(water_state, "resolve_canonical_root_zone_profile", recorded)
    row = {"taw_mm": 100.0, "raw_mm": 37.4, "decision": "auto:irrigation_unobserved"}
    if expert:
        row["decision"] += ";depletion_fraction_expert:v-1"
    out = asyncio.run(
        water_state.resolve_canonical_water_state(
            FakeConn(ledger_values=row), tenant_id="tenant-1", field_id="fld-1", horizon_days=3
        )
    )
    table = depletion_fraction("maize", 2.0)[0]
    assert table != 0.374
    assert asked == [0.374 if expert else table]
    assert out.evidence.get("raw_calibration_version") == ("v-1" if expert else None)
    assert not {"decision", "taw_mm", "raw_mm"} & set(out.evidence["ledger"])


@pytest.mark.parametrize("activation", [None, {"raw_fraction": 0.374, "version": "v-2"}])
def test_a_persons_depletion_takes_the_activation_in_force_as_the_recommendation_does(
    monkeypatch, canonical_patches, activation
):
    """A person's entry carries no threshold: the plan and the recommendation must agree."""
    import api.canonical_water_state as water_state
    from api.water_ledger_inputs import depletion_fraction

    asked, root_zone = [], water_state.resolve_canonical_root_zone_profile

    async def recorded(*args, **kwargs):
        asked.append(kwargs["raw_fraction"])
        return await root_zone(*args, **kwargs)

    async def in_force(conn, **kwargs):
        read_for.append(kwargs)
        return activation

    read_for = []
    monkeypatch.setattr(water_state, "resolve_canonical_root_zone_profile", recorded)
    monkeypatch.setattr(water_state, "active_raw_activation", in_force)
    out = asyncio.run(
        water_state.resolve_canonical_water_state(
            FakeConn(ledger_values={"taw_mm": None, "raw_mm": None, "decision": "قياس"}),
            tenant_id="tenant-1",
            field_id="fld-1",
            horizon_days=3,
        )
    )
    assert read_for == [{"tenant_id": "tenant-1", "field_id": "fld-1", "season_id": "sea-1"}]
    assert asked == [0.374 if activation else depletion_fraction("maize", 2.0)[0]]
    assert out.evidence.get("raw_calibration_version") == ("v-2" if activation else None)


def test_unmodelled_runoff_is_declared_not_reported_as_a_measured_zero(canonical_patches):
    """صفرٌ صريح يُقرأ قياساً، والجريانُ غيرُ منمذَجٍ أصلاً في هذا المُنتِج.

    والأثرُ اتّجاهيّ لا عشوائيّ: كلُّ المطر يُحتسَب فعّالاً ⇒ يُبخَس الاستنزافُ ويُنقَص
    الريّ، وأشدُّه على المنحدرات. والمستهلكون يُبدِلون صفراً عند الغياب، فالحسابُ لا
    يتغيّر — يتغيّر ادّعاؤه، ويصير النقصُ ظاهراً في `limitations` بدل أن يختفي في رقم.
    """
    from api.canonical_water_state import resolve_canonical_water_state

    out = asyncio.run(
        resolve_canonical_water_state(
            FakeConn(), tenant_id="tenant-1", field_id="fld-1", horizon_days=3
        )
    )
    assert all("runoff_mm" not in day for day in out.forecast), (
        "عاد الصفرُ المختلَق إلى التنبّؤ القانونيّ — وهو يمرّ إلى "
        "`daily_runoff_mm_by_date` فيدخل حسابَ المطر الفعّال بوصفه قياساً."
    )
    assert any("runoff" in limitation for limitation in out.limitations), (
        "الجريانُ غيرُ منمذَج ولا يُعلَن — وهو النقصُ الذي يُخفيه الصفر."
    )


@pytest.mark.parametrize("bad", [None, -1, True, "0", float("nan"), float("inf")])
@pytest.mark.parametrize("source", ["rain", "et0"])
def test_invalid_weather_cannot_be_verified(monkeypatch, canonical_patches, source, bad):
    import api.canonical_water_state as c

    forecast, et0 = c.get_weather_forecast, c.get_et0_series

    async def weather(*args, **kwargs):
        out = await forecast(*args, **kwargs)
        out["days"][0]["precipitation_mm"] = bad
        return out

    async def series(**kwargs):
        out = await et0(**kwargs)
        out["daily_et0_mm"][0] = bad
        return out

    monkeypatch.setattr(
        c,
        "get_weather_forecast" if source == "rain" else "get_et0_series",
        weather if source == "rain" else series,
    )
    out = asyncio.run(
        c.resolve_canonical_water_state(
            FakeConn(), tenant_id="tenant-1", field_id="fld-1", horizon_days=1
        )
    )
    assert out["status"] == "blocked"
    assert out["reason"] == (
        "canonical_rain_incomplete" if source == "rain" else "canonical_et0_incomplete"
    )


def test_missing_rain_is_not_a_dry_day(monkeypatch, canonical_patches):
    import api.canonical_water_state as c

    forecast = c.get_weather_forecast

    async def weather(*args, **kwargs):
        out = await forecast(*args, **kwargs)
        del out["days"][0]["precipitation_mm"]
        return out

    monkeypatch.setattr(c, "get_weather_forecast", weather)
    out = asyncio.run(
        c.resolve_canonical_water_state(
            FakeConn(), tenant_id="tenant-1", field_id="fld-1", horizon_days=1
        )
    )
    assert out["status"] == "blocked"
    assert out["reason"] == "canonical_rain_incomplete"


def test_explicit_zero_weather_and_real_elevation_survive(monkeypatch, canonical_patches):
    import api.canonical_water_state as c

    async def et0(**kwargs):
        assert kwargs["elevation_m"] == -50.0
        return {"daily_et0_mm": [0.0]}

    monkeypatch.setattr(c, "get_et0_series", et0)
    out = asyncio.run(
        c.resolve_canonical_water_state(
            FakeConn(elevation=-50.0), tenant_id="tenant-1", field_id="fld-1", horizon_days=1
        )
    )
    assert out.operational_eligible is True
    assert out.forecast[0]["rain_mm"] == 0.0
    assert out.forecast[0]["et0_mm"] == 0.0
    assert out.evidence["location"]["elevation_m"] == -50.0


@pytest.mark.parametrize("bad", [None, True, "2000", float("nan"), float("inf")])
def test_elevation_is_never_invented(canonical_patches, bad):
    from api.canonical_water_state import resolve_canonical_water_state

    out = asyncio.run(
        resolve_canonical_water_state(
            FakeConn(elevation=bad), tenant_id="tenant-1", field_id="fld-1", horizon_days=1
        )
    )
    assert out["status"] == "blocked"
    assert out["reason"] == "canonical_field_elevation_missing"


@pytest.mark.parametrize("offsets", [[-1, 0], [1, 2], [0, 0], [0, 2], [0, None]])
def test_forecast_must_cover_current_contiguous_dates(monkeypatch, canonical_patches, offsets):
    import api.canonical_water_state as c

    forecast = c.get_weather_forecast

    async def weather(*args, **kwargs):
        out = await forecast(*args, **kwargs)
        for day, offset in zip(out["days"], offsets, strict=True):
            day["date"] = (
                None
                if offset is None
                else (datetime.now(UTC).date() + timedelta(days=offset)).isoformat()
            )
        return out

    monkeypatch.setattr(c, "get_weather_forecast", weather)
    out = asyncio.run(
        c.resolve_canonical_water_state(
            FakeConn(), tenant_id="tenant-1", field_id="fld-1", horizon_days=2
        )
    )
    assert out["status"] == "blocked"
    assert out["reason"] == "weather_forecast_dates_invalid"


def test_forecast_uses_provider_calendar_at_utc_date_boundary(monkeypatch, canonical_patches):
    import api.canonical_water_state as c

    today = datetime.now(UTC).date()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.combine(today, datetime.min.time(), tzinfo=UTC).replace(hour=22)

    forecast = c.get_weather_forecast

    async def weather(*args, **kwargs):
        out = await forecast(*args, **kwargs)
        out["timezone"] = "Asia/Aden"
        out["days"][0]["date"] = (today + timedelta(days=1)).isoformat()
        return out

    monkeypatch.setattr(c, "datetime", Clock)
    monkeypatch.setattr(c, "get_weather_forecast", weather)
    out = asyncio.run(
        c.resolve_canonical_water_state(
            FakeConn(), tenant_id="tenant-1", field_id="fld-1", horizon_days=1
        )
    )
    assert out.operational_eligible is True
    assert out.forecast[0]["date"] == (today + timedelta(days=1)).isoformat()
    # One Aden day ends at Aden midnight (UTC+3), i.e. 21:00 UTC on the same date.
    assert (
        out.forecast_window_end_utc
        == datetime.combine(today + timedelta(days=1), datetime.min.time(), UTC)
        .replace(hour=21)
        .isoformat()
    )


@pytest.mark.parametrize(
    "key,bad,reason",
    [
        ("depletion_mm", -1, "invalid_ground_truth_depletion"),
        ("depletion_mm", float("nan"), "invalid_ground_truth_depletion"),
        ("depletion_mm", float("inf"), "invalid_ground_truth_depletion"),
        ("confidence", float("nan"), "invalid_depletion_confidence"),
        ("confidence", 1.1, "invalid_depletion_confidence"),
        ("ledger_date", None, "invalid_water_ledger_date"),
    ],
)
def test_invalid_ledger_is_blocked(canonical_patches, key, bad, reason):
    from api.canonical_water_state import resolve_canonical_water_state

    out = asyncio.run(
        resolve_canonical_water_state(
            FakeConn(ledger_values={key: bad}),
            tenant_id="tenant-1",
            field_id="fld-1",
            horizon_days=1,
        )
    )
    assert out["status"] == "blocked"
    assert out["reason"] == reason


@pytest.mark.parametrize("ahead, reason", [(1, None), (2, "water_ledger_date_in_future")])
def test_the_day_of_the_ledger_is_the_fields_own(canonical_patches, monkeypatch, ahead, reason):
    """At 22:00 UTC tomorrow has begun in Aden: its balance is today's, and the next day's is not."""
    from api import canonical_water_state as c

    today = datetime.now(UTC).date()

    class Clock(datetime):
        @classmethod
        def now(cls, tz=None):
            return datetime.combine(today, datetime.min.time(), tzinfo=UTC).replace(hour=22)

    forecast = c.get_weather_forecast

    async def weather(*args, **kwargs):
        out = await forecast(*args, **kwargs)
        out["timezone"] = "Asia/Aden"
        out["days"][0]["date"] = (today + timedelta(days=1)).isoformat()
        return out

    monkeypatch.setattr(c, "datetime", Clock)
    monkeypatch.setattr(c, "get_weather_forecast", weather)
    out = asyncio.run(
        c.resolve_canonical_water_state(
            FakeConn(ledger_values={"ledger_date": today + timedelta(days=ahead)}),
            tenant_id="tenant-1",
            field_id="fld-1",
            horizon_days=1,
        )
    )
    if reason:
        assert (out["status"], out["reason"]) == ("blocked", reason)
    else:
        assert out.operational_eligible is True, out


def test_the_planners_ask_for_the_newest_day_as_the_guard_does():
    """The guard's own query is proven on PostgreSQL, a cleared day among the cases."""
    from api.irrigation_state_guard import LATEST_LEDGER_ROW_SQL

    def rule(text):
        found = re.search(
            r"AND ledger_date ?<= ?\$\d.*?ORDER BY ledger_date DESC LIMIT 1", text, re.S
        )
        return re.sub(r"[\s\"]|(?<=\$)\d", "", found.group(0))

    api = Path(__file__).resolve().parents[1] / "services/sahool-platform/api"
    for name in (
        "canonical_water_state.py",
        "irrigation_runtime_orchestrator.py",
        "field_state_projection.py",
    ):
        assert rule((api / name).read_text(encoding="utf-8")) == rule(LATEST_LEDGER_ROW_SQL), name


def test_future_ledger_is_not_fresh(canonical_patches):
    from api.canonical_water_state import resolve_canonical_water_state

    out = asyncio.run(
        resolve_canonical_water_state(
            FakeConn(ledger_values={"ledger_date": datetime.now(UTC).date() + timedelta(days=20)}),
            tenant_id="tenant-1",
            field_id="fld-1",
            horizon_days=1,
        )
    )
    assert out["status"] == "blocked"
    assert out["reason"] == "water_ledger_date_in_future"


def test_stale_ledger_remains_degraded(canonical_patches):
    from api.canonical_water_state import resolve_canonical_water_state

    out = asyncio.run(
        resolve_canonical_water_state(
            FakeConn(ledger_values={"ledger_date": datetime.now(UTC).date() - timedelta(days=4)}),
            tenant_id="tenant-1",
            field_id="fld-1",
            horizon_days=1,
        )
    )
    assert out.operational_eligible is False
    assert out.quality_status == "degraded"


def test_canonical_state_blocks_without_ledger(canonical_patches):
    from api.canonical_water_state import resolve_canonical_water_state

    out = asyncio.run(
        resolve_canonical_water_state(
            FakeConn(ledger=False), tenant_id="tenant-1", field_id="fld-1"
        )
    )
    assert out["status"] == "blocked"
    assert out["reason"] == "no_ground_truth_depletion"


def test_canonical_state_blocks_without_root_zone(monkeypatch, canonical_patches):
    import api.canonical_water_state as c
    from api.canonical_water_state import resolve_canonical_water_state

    async def blocked(*args, **kwargs):
        return {"status": "blocked", "reason": "governed_soil_hydraulic_profile_missing"}

    monkeypatch.setattr(c, "resolve_canonical_root_zone_profile", blocked)
    out = asyncio.run(
        resolve_canonical_water_state(
            FakeConn(), tenant_id="tenant-1", field_id="fld-1", horizon_days=2
        )
    )
    assert out["status"] == "blocked"
    assert out["reason"] == "governed_soil_hydraulic_profile_missing"


def test_operational_route_carries_source_digests(monkeypatch, canonical_patches):
    from types import SimpleNamespace

    import api.routers.irrigation_mpc as route
    from api.canonical_water_state import resolve_canonical_water_state

    aquifer_checks = []
    season_graph_checks = []

    class FieldConnection(FakeConn):
        async def fetchval(self, sql, *args):
            if "FROM field_irrigation_source_assignments" in sql:
                assert "s.source_type = 'well'" in sql
                field_id, start, end, tenant_id = args
                assert (field_id, tenant_id) == ("fld-1", "tenant-1")
                # The plan covers today's local (here UTC) calendar day, so the well window
                # ends at the next local midnight, never a full 24 h past "now".
                today = datetime.now(UTC).date()
                assert end == datetime.combine(today + timedelta(days=1), datetime.min.time(), UTC)
                assert start < end <= start + timedelta(days=1)
                aquifer_checks.append(field_id)
                return False  # This field has no overlapping well binding.
            if "FROM canonical_irrigation_capability_graphs" in sql:
                assert args == ("tenant-1", "fld-1", "sea-1")
                assert len(snapshots) == 1
                season_graph_checks.append(args)
                return False  # No well graph exists in this canonical season.
            return await super().fetchval(sql, *args)

        async def fetchrow(self, sql, *args):
            if "SELECT 1 FROM fields" in sql:
                assert args == ("fld-1",)
                return Row(field_id="fld-1")
            return await super().fetchrow(sql, *args)

        async def fetch(self, sql, field_id, now=None, sample_qualities=None):
            if "rain_source" in sql:
                return []
            assert "FROM field_irrigation_source_assignments" in sql
            assert "q.quality = ANY($3::text[])" in sql
            assert field_id == "fld-1"
            assert sample_qualities == ["certified", "field_validated", "laboratory_verified"]
            return []

    user = SimpleNamespace(tenant_id="tenant-1")
    conn = FieldConnection()

    @asynccontextmanager
    async def tenant_connection(actor):
        assert actor is user
        yield conn

    snapshots = []

    async def observe_resolution(connection, *, tenant_id, field_id, horizon_days):
        assert getattr(connection, "_conn", connection) is conn  # the tenant conn, via the lease
        assert (tenant_id, field_id, horizon_days) == ("tenant-1", "fld-1", 1)
        # The window comes from the resolved forecast, so resolution precedes the check.
        assert aquifer_checks == []
        assert season_graph_checks == []
        snapshot = await resolve_canonical_water_state(
            connection, tenant_id=tenant_id, field_id=field_id, horizon_days=horizon_days
        )
        snapshots.append(snapshot)
        return snapshot

    monkeypatch.setattr(route, "tenant_connection", tenant_connection)
    monkeypatch.setattr(route, "resolve_canonical_water_state", observe_resolution)
    held = {"applied_water_status": "volume_untracked", "applied_water_hold": {"reasons": []}}

    async def applied_water(actor, field_id):
        assert (actor, field_id) == (user, "fld-1")
        return held

    monkeypatch.setattr(route, "_applied_water", applied_water)
    request = route.RecommendationRequest(horizon_days=1)
    out = asyncio.run(route.irrigation_mpc_recommendation("fld-1", request, user=user))

    assert out.items() >= held.items()  # an amount for a held field says that it is held
    assert aquifer_checks == ["fld-1"]
    assert season_graph_checks == [("tenant-1", "fld-1", "sea-1")]
    (snapshot,) = snapshots
    assert out["mode"] == "operational"
    provenance = out["facts_provenance"]
    assert provenance["ledger_snapshot_hash"] == snapshot.water_state_digest
    assert provenance["weather_snapshot_hash"] == snapshot.weather_snapshot_digest
    assert provenance["soil_snapshot_hash"] == snapshot.soil_profile_digest


def test_variety_comes_from_cultivar_only_never_seed_variety_source(monkeypatch, canonical_patches):
    """F1 contract: cultivar=NULL + seed_variety_source='XYZ' ⇒ variety=None (generic
    tier), never 'XYZ'. seed_variety_source is the seed supplier (v42), not a variety."""
    import inspect

    import api.canonical_water_state as c
    from api.canonical_water_state import resolve_canonical_water_state

    captured = {}

    async def root_zone(*args, **kwargs):
        captured.update(kwargs)
        return {"status": "blocked", "reason": "stop_here"}

    monkeypatch.setattr(c, "resolve_canonical_root_zone_profile", root_zone)

    class SupplierConn(FakeConn):
        async def fetchrow(self, sql, *args):
            if "FROM seasons" in sql and "season_id" in sql:
                assert "seed_variety_source" not in sql, (
                    "variety path must not read the supplier column"
                )
                # The row may still physically carry the column; it must be ignored.
                return Row(
                    season_id="sea-1",
                    sowing_date=date.today(),
                    crops=["maize"],
                    cultivar=None,
                    seed_variety_source="XYZ",
                )
            return await super().fetchrow(sql, *args)

    asyncio.run(
        resolve_canonical_water_state(
            SupplierConn(), tenant_id="tenant-1", field_id="fld-1", horizon_days=1
        )
    )
    assert "variety" in captured
    assert captured["variety"] is None
    # No CODE line (comments excluded — the source contract comment names the
    # column deliberately) may reference the supplier column in this module.
    code_lines = [ln for ln in inspect.getsource(c).splitlines() if not ln.lstrip().startswith("#")]
    assert not any("seed_variety_source" in ln for ln in code_lines)


# canonical_water_state transitively imports platform runtime modules (field_context /
# weather_service_client) that require fastapi. The root "Unit Tests" CI job runs pure-logic
# tests_v9 without fastapi installed, so skip this module there (same precedent as the MPC
# route tests). It still runs anywhere fastapi is present.
pytestmark = [
    pytest.mark.unit,
    pytest.mark.skipif(find_spec("fastapi") is None, reason="requires fastapi (platform runtime)"),
]


# CANONICAL-WATER-STATE-ET0-INPUT-KEYS-01 — شاهدٌ تنفيذيّ من مُخرَج الطقس الحقيقيّ إلى نواة ET0 الحقيقيّة:
# حمولةُ مزوّدٍ بشكل Open-Meteo ⇒ ``normalize_daily`` ⇒ ``build_canonical_weather_state`` ⇒ ``forecast_view``
# (ما يُرجِعه ``/v1/weather/forecast`` فعلاً) ⇒ ``resolve_canonical_water_state`` ⇒ ``et0_series_product``
# (نواة المحرّك نفسها، بلا HTTP). لا يُزيَّف طرفٌ يحمل أسماءَ الحقول.
_WEATHER_SERVICE = (
    __import__("pathlib").Path(__file__).resolve().parents[1] / "services/weather-service"
)


@functools.cache
def _et0_engine():
    """The weather service's ET0 module, imported once; its path is added only if absent."""
    if str(_WEATHER_SERVICE) not in sys.path:
        sys.path.insert(0, str(_WEATHER_SERVICE))
    import et0

    return et0


def _clear_day_radiation(day, *, lat_deg=_FIELD_LAT, elevation_m=_FIELD_ELEVATION_M):
    """A clear day's shortwave sum below the engine's own Rso ceiling, FAO-56 Eq. 37.

    A fixed 24 MJ/m² exceeded 1.10·Rso + 0.5 at 15.5°N from 11 to 29 December, so the
    real-forecast test turned to Hargreaves on those dates (lab receipt 1788-v4).
    """
    et0 = _et0_engine()
    ra = et0.extraterrestrial_radiation_mj(lat_deg, day.timetuple().tm_yday)
    return round(0.9 * et0.clear_sky_radiation_mj(ra, elevation_m), 2)


def _provider_daily(n, *, with_rh=True, with_mean_wind=True, start=None):
    start = start or datetime.now(UTC).date()
    daily = {
        "time": [(start + timedelta(days=i)).isoformat() for i in range(n)],
        "temperature_2m_max": [32.0] * n,
        "temperature_2m_min": [18.0] * n,
        "precipitation_sum": [0.0] * n,
        "et0_fao_evapotranspiration": [6.1] * n,
        "wind_speed_10m_max": [36.0] * n,  # كم/س ⇒ 10 م/ث — القصوى، لا تُستعمَل
        "shortwave_radiation_sum": [
            _clear_day_radiation(start + timedelta(days=i)) for i in range(n)
        ],
    }
    if with_rh:
        daily["relative_humidity_2m_mean"] = [40.0] * n
    if with_mean_wind:
        daily["wind_speed_10m_mean"] = [10.8] * n  # كم/س ⇒ 3 م/ث على 10م
    return {"daily": daily, "timezone": "UTC"}


@pytest.fixture
def real_weather_chain(monkeypatch, canonical_patches):
    import api.canonical_water_state as c

    _et0_engine()  # puts the weather service on sys.path once
    from canonical_weather_state import build_canonical_weather_state, forecast_view
    from et0 import et0_series_product
    from open_meteo import normalize_daily

    seen = {}

    def install(**provider_kw):
        async def forecast(lat, lon, *, days, **_):
            series = normalize_daily(
                _provider_daily(days, **provider_kw),
                lat=lat,
                lon=lon,
                source="open-meteo",
                model="best_match",
            )
            state = build_canonical_weather_state(
                lat_deg=lat, valid_time=series["range"]["start"], forecast_series=series
            )
            return forecast_view(state)

        async def et0(**kwargs):
            seen.update(kwargs)
            kwargs.pop("tenant_id", None)
            return et0_series_product(**kwargs)

        monkeypatch.setattr(c, "get_weather_forecast", forecast)
        monkeypatch.setattr(c, "get_et0_series", et0)
        return seen

    return install


def _resolve(horizon=3):
    from api.canonical_water_state import resolve_canonical_water_state

    return asyncio.run(
        resolve_canonical_water_state(
            FakeConn(), tenant_id="tenant-1", field_id="fld-1", horizon_days=horizon
        )
    )


def test_the_real_forecast_reaches_penman_monteith_with_converted_wind(real_weather_chain):
    seen = real_weather_chain()
    out = _resolve()
    # المفاتيحُ التي يُصدِرها المُطبِّع فعلاً تصل إلى المحرّك.
    assert seen["daily_rh_mean_pct"] == [40.0] * 3
    # 10.8 كم/س ⇒ 3.0 م/ث على 10م ⇒ ×4.87/ln(67.8·10−5.42) ≈ 0.748 ⇒ 2.244 م/ث على 2م.
    assert seen["daily_wind_2m_ms"] == [pytest.approx(2.244, abs=1e-3)] * 3
    # لا القصوى (10 م/ث) ولا المتوسّطُ غيرُ المحوَّل (3 م/ث).
    assert all(w not in (10.0, 3.0) for w in seen["daily_wind_2m_ms"])
    assert [d["et0_method"] for d in out.forecast] == ["fao56_penman_monteith"] * 3
    assert out.quality_status == "verified"
    assert not any("et0_reference_unavailable" in x for x in out.limitations)


@pytest.mark.parametrize("year", [2026, 2028], ids=["common-year", "leap-year"])
def test_the_fixture_forecast_is_penman_monteith_on_every_day_of_the_year(year):
    """Clock-free guard: on every day of a common and a leap year, the fixture's clear-day
    radiation stays under the engine's Rso ceiling at the fixture field's site, whatever
    date the real-forecast test runs on (it dates the forecast from today)."""
    start = date(year, 1, 1)
    days = (date(year + 1, 1, 1) - start).days
    daily = _provider_daily(days, start=start)["daily"]
    assert daily["time"][0] == f"{year}-01-01" and daily["time"][-1] == f"{year}-12-31"
    product = _et0_engine().et0_series_product(
        daily_t_min=daily["temperature_2m_min"],
        daily_t_max=daily["temperature_2m_max"],
        lat_deg=_FIELD_LAT,
        elevation_m=_FIELD_ELEVATION_M,
        daily_solar_rad_mj_m2=daily["shortwave_radiation_sum"],
        daily_rh_mean_pct=daily["relative_humidity_2m_mean"],
        daily_wind_2m_ms=[2.244] * days,
        daily_dates=daily["time"],
    )
    off = [
        d
        for d, m in zip(daily["time"], product["methods"], strict=True)
        if m != "fao56_penman_monteith"
    ]
    assert off == []


@pytest.mark.parametrize(
    "provider_kw", [{"with_rh": False}, {"with_mean_wind": False}], ids=["no-rh", "no-mean-wind"]
)
def test_a_missing_pm_input_degrades_and_never_borrows_the_max_wind(
    real_weather_chain, provider_kw
):
    seen = real_weather_chain(**provider_kw)
    out = _resolve()
    assert [d["et0_method"] for d in out.forecast] == ["hargreaves_fallback"] * 3
    if not provider_kw.get("with_mean_wind", True):
        assert seen["daily_wind_2m_ms"] == [None] * 3  # القصوى لا تملأ الغياب
    assert out.quality_status == "degraded"
    assert out.operational_eligible is True  # ET0 متدهورٌ لا غائب
    assert any("et0_reference_unavailable: 3/3" in x for x in out.limitations)


def test_an_engine_that_does_not_declare_its_method_is_not_reference(canonical_patches):
    """مُنتِجٌ لا يُعلِن ``methods`` (كالبديل في الحزمة أعلاه) يُعدّ متدهوراً — لا «verified» افتراضاً."""
    out = _resolve(horizon=1)
    assert out.forecast[0]["et0_method"] is None
    assert out.quality_status == "degraded"


def _window_state(end):
    from types import SimpleNamespace

    return SimpleNamespace(forecast_window_end_utc=end)


@pytest.mark.parametrize(
    "raw",
    [None, "", "not-a-time", "2026-11-29T00:00:00", "2026-11-28T11:00:00+00:00"],
)
def test_daily_well_window_never_narrows_without_a_later_bound(raw):
    from api.routers.irrigation_mpc import daily_well_window_end

    now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    state = None if raw is None else _window_state(raw)
    # Missing, unparsable, naive or past bounds keep the wider now + horizon window.
    assert daily_well_window_end(state, now, 2) == now + timedelta(days=2)


def test_daily_well_window_ends_at_the_forecast_local_midnight():
    from api.routers.irrigation_mpc import daily_well_window_end

    now = datetime(2026, 11, 28, 12, 0, tzinfo=UTC)
    end = daily_well_window_end(_window_state("2026-11-28T21:00:00+00:00"), now, 1)
    assert end == datetime(2026, 11, 28, 21, 0, tzinfo=UTC)
    # A bound beyond now + horizon is capped: the window can only shrink, never widen.
    capped = daily_well_window_end(_window_state("2026-12-09T00:00:00+00:00"), now, 1)
    assert capped == now + timedelta(days=1)


def test_tomorrows_well_no_longer_blocks_todays_daily_plan(monkeypatch, canonical_patches):
    """IRR-DAILY-MPC-WELL-WINDOW-OVERREACH-01: an assignment that starts after the forecast's
    last local day is outside a one-day plan; one that overlaps today still blocks."""
    from types import SimpleNamespace

    import api.routers.irrigation_mpc as route

    today = datetime.now(UTC).date()
    local_midnight = datetime.combine(today + timedelta(days=1), datetime.min.time(), UTC)

    def connection(well_from):
        class Conn(FakeConn):
            async def fetchval(self, sql, *args):
                if "FROM field_irrigation_source_assignments" in sql:
                    _field, start, end, _tenant = args
                    return well_from < end  # SQL: valid_from < $3 AND open-ended
                if "FROM canonical_irrigation_capability_graphs" in sql:
                    return False
                return await super().fetchval(sql, *args)

        return Conn()

    user = SimpleNamespace(tenant_id="tenant-1")
    for well_from, blocked in (
        (local_midnight + timedelta(hours=6), False),  # tomorrow morning
        (local_midnight - timedelta(seconds=1), True),  # still today
    ):
        conn = connection(well_from)

        @asynccontextmanager
        async def tenant_connection(actor, _conn=conn):
            yield _conn

        monkeypatch.setattr(route, "tenant_connection", tenant_connection)
        out = asyncio.run(route._source_canonical_water(user, "fld-1", 1))
        if blocked:
            assert out == {
                "status": "blocked",
                "reason": "AQUIFER_ALLOCATION_UNVERIFIED",
                "field_id": "fld-1",
            }
        else:
            assert getattr(out, "season_id", None) == "sea-1", out


@pytest.mark.parametrize("status", [422, 404, 503])
@pytest.mark.parametrize("well_blocks", [True, False])
def test_the_well_gate_still_precedes_an_unresolvable_water_state(monkeypatch, well_blocks, status):
    """A field whose canonical state cannot be resolved (no location, unknown field, weather
    outage) is still reported as blocked by its well, as on main where the well check ran
    first for every field; only an unblocked field surfaces the original error, unchanged.
    Integration proof: test_operational_http_well_gate_precedes_daily_submit_and_hourly_persistence."""
    from types import SimpleNamespace

    import api.routers.irrigation_mpc as route
    from fastapi import HTTPException

    windows = []

    async def blocker(conn, field_id, *, tenant_id, start, end, season_id=None):
        windows.append((end - start, season_id))
        return "AQUIFER_ALLOCATION_UNVERIFIED" if well_blocks else None

    error = HTTPException(status_code=status, detail="synthetic resolution error")

    async def unresolvable(*args, **kwargs):
        raise error

    @asynccontextmanager
    async def tenant_connection(actor):
        yield object()

    monkeypatch.setattr(route, "tenant_connection", tenant_connection)
    monkeypatch.setattr(route, "resolve_canonical_water_state", unresolvable)
    monkeypatch.setattr(route, "aquifer_allocation_blocker", blocker)
    user = SimpleNamespace(tenant_id="tenant-1")
    if well_blocks:
        out = asyncio.run(route._source_canonical_water(user, "fld-1", 2))
        assert out == {
            "status": "blocked",
            "reason": "AQUIFER_ALLOCATION_UNVERIFIED",
            "field_id": "fld-1",
        }
    else:
        with pytest.raises(HTTPException) as raised:
            asyncio.run(route._source_canonical_water(user, "fld-1", 2))
        assert raised.value is error
    # Without a resolved state the check keeps the wider window and no season narrowing.
    assert windows == [(timedelta(days=2), None)]


# IRRIGATION-AQUIFER-ALLOCATION-UNVERIFIED-01: an approved shared-aquifer share caps the daily
# plan instead of the blanket well block; without one the block stays.
_AREA_HA = 2.0


def _aquifer_plan(remaining, *, kind="approved"):
    from decimal import Decimal

    from api import irrigation_source_binding as ab

    now = datetime.now(UTC)
    start = now.replace(hour=0, minute=0, second=0, microsecond=0)
    view = ab.AquiferAllocationView(
        schema_version=ab.SCHEMA_VERSION,
        budget_id="budget-1",
        budget_version="v7",
        budget_kind=kind,
        operational_authority=kind == "approved",
        shared_resource_id="cert-fixture:aquifer",
        water_source_id="src-1",
        season_id="authority-season",
        field_id="fld-1",
        window_start=now,
        window_end=now + timedelta(hours=6),
        period_start=start,
        period_end=start + timedelta(days=1),
        valid_from=start,
        valid_to=start + timedelta(days=30),
        share_m3=Decimal("100"),
        used_m3=Decimal("100") - Decimal(remaining),
        unsettled_reserved_m3=Decimal(0),
        remaining_m3=Decimal(remaining),
        deficit_m3=Decimal(0),
        authority_ref="cert-fixture:water-authority-order",
        approved_by="cert-fixture-approver",
        approved_at=start,
        budget_digest="b" * 64,
        digest="d" * 64,
    )
    return ab.AquiferPlanBudget(
        schema_version=ab.PLAN_SCHEMA_VERSION,
        field_id="fld-1",
        window_start=now,
        window_end=now + timedelta(hours=6),
        periods=(view,),
        remaining_m3=Decimal(remaining),
        operational_authority=kind == "approved",
        digest="e" * 64,
    )


def _well_field_recommendation(
    monkeypatch, plan, *, depletion=45.0, area=_AREA_HA, well=True, seam=True
):
    """The real daily route for a field on a well, with a seam-injected aquifer budget."""
    from types import SimpleNamespace

    import api.routers.irrigation_mpc as route

    reads = []

    class Conn(FakeConn):
        async def fetchval(self, sql, *args):
            if "FROM field_irrigation_source_assignments" in sql:
                return well
            if "FROM canonical_irrigation_capability_graphs" in sql:
                return False
            if "SELECT area_ha FROM fields" in sql:
                return area
            return await super().fetchval(sql, *args)

        async def fetchrow(self, sql, *args):
            if "SELECT 1 FROM fields" in sql:
                return Row(field_id="fld-1")
            return await super().fetchrow(sql, *args)

    conn = Conn(ledger_values={"depletion_mm": depletion})

    @asynccontextmanager
    async def tenant_connection(actor):
        yield conn

    async def budget(connection, *, tenant_id, field_id, start, end):
        assert getattr(connection, "_conn", connection) is conn and (tenant_id, field_id) == (
            "tenant-1",
            "fld-1",
        )
        assert start < end
        reads.append((start, end))
        return plan

    async def no_salinity_bindings(user, field_id):
        return []

    monkeypatch.setattr(route, "tenant_connection", tenant_connection)
    monkeypatch.setattr(route, "_active_field_source_bindings", no_salinity_bindings)
    if seam:
        # raising=False: on the pre-wiring route the seam does not exist and the well blocks.
        monkeypatch.setattr(route, "approved_aquifer_plan_budget", budget, raising=False)
    user = SimpleNamespace(tenant_id="tenant-1")
    request = route.RecommendationRequest(horizon_days=3)
    out = asyncio.run(route.irrigation_mpc_recommendation("fld-1", request, user=user))
    return out, reads


def test_an_unbudgeted_daily_plan_would_exceed_the_share(monkeypatch, canonical_patches):
    """Control: the same field without a well plans more than the 5 m³ share below."""
    out, reads = _well_field_recommendation(monkeypatch, None, well=False)
    assert out["mode"] == "operational" and reads == []
    assert out["decision"]["horizon_total_irrigation_mm"] * _AREA_HA * 10 > 5


def test_approved_aquifer_share_caps_the_daily_plan(monkeypatch, canonical_patches):
    from decimal import Decimal

    plan = _aquifer_plan("5")
    out, reads = _well_field_recommendation(monkeypatch, plan)
    assert out.get("mode") == "operational", out
    assert len(reads) == 1
    decision = out["decision"]
    total_mm = decision["horizon_total_irrigation_mm"]
    # The planned groundwater never exceeds what remains of the share.
    assert total_mm > 0
    assert Decimal(total_mm) * Decimal(_AREA_HA) * 10 <= Decimal("5") + Decimal("1e-9")
    assert "WATER_BUDGET_LIMITED" in decision["reason_codes"]
    trace = decision["constraint_trace"]["water_allocation"]
    assert trace["digest"] == plan.digest
    assert trace["periods"] == [
        {
            "budget_id": "budget-1",
            "budget_version": "v7",
            "budget_digest": "b" * 64,
            "authority_ref": "cert-fixture:water-authority-order",
        }
    ]
    assert decision["constraint_trace"]["season_budget_mm"] == trace["cap_mm"] == 0.25
    evidence = out["facts_provenance"]["aquifer_allocation"]
    assert evidence["digest"] == plan.digest and evidence["remaining_m3"] == "5"
    assert evidence["periods"][0]["authority_ref"] == "cert-fixture:water-authority-order"
    assert evidence["planned_groundwater_m3"] <= 5 + 1e-9


def test_an_exhausted_aquifer_share_holds_the_daily_plan(monkeypatch, canonical_patches):
    out, _ = _well_field_recommendation(monkeypatch, _aquifer_plan("0"))
    assert out.get("mode") == "operational", out
    decision = out["decision"]
    assert decision["decision"] == "hold"
    assert decision["horizon_total_irrigation_mm"] == 0
    assert "WATER_BUDGET_LIMITED" in decision["reason_codes"]


@pytest.mark.parametrize("plan", [None, "synthetic"])
def test_a_well_without_an_approved_share_stays_blocked(monkeypatch, canonical_patches, plan):
    from api import irrigation_source_binding as ab

    synthetic = _aquifer_plan("50", kind="declared_synthetic")

    async def read(conn, **kwargs):
        return None if plan is None else synthetic

    # The real operational filter runs: a declared synthetic share never unblocks a
    # recommendation, and no share keeps today's block.
    monkeypatch.setattr(ab, "aquifer_plan_budget", read)
    out, _ = _well_field_recommendation(monkeypatch, None, seam=False)
    assert out["status"] == "blocked" and out["reason"] == "AQUIFER_ALLOCATION_UNVERIFIED"
    assert "decision" not in out


def test_a_budgeted_well_field_without_an_area_is_blocked(monkeypatch, canonical_patches):
    out, _ = _well_field_recommendation(monkeypatch, _aquifer_plan("5"), area=None)
    assert out["status"] == "blocked" and out["reason"] == "valid_field_area_required"


def test_the_daily_cap_rounds_down_to_the_share():
    from decimal import Decimal

    from api.routers.irrigation_mpc import aquifer_depth_cap_mm

    # The cap is a multiple of the published depth precision (0.01 mm), so publishing the
    # decision with round(x, 2) can never lift it above the share.
    for remaining, area in (
        ("5", 2.0),
        ("1", 3.0),
        ("0.000001", 0.7),
        ("123.456789", 1.1),
        ("2.52", 2.0),
        ("0.2", 2.0),
    ):
        cap = aquifer_depth_cap_mm(Decimal(remaining), area)
        published = Decimal(str(round(cap, 2)))
        assert published == Decimal(str(cap)).quantize(Decimal("0.01"))
        assert Decimal(cap) * Decimal(area) * 10 <= Decimal(remaining)
        assert published * Decimal(area) * 10 <= Decimal(remaining)
        assert Decimal(remaining) - published * Decimal(area) * 10 < Decimal(area) * 10 * Decimal(
            "0.01"
        )
    assert aquifer_depth_cap_mm(Decimal(0), 2.0) == 0.0
    assert aquifer_depth_cap_mm(Decimal("0.19"), 2.0) == 0.0


def test_the_published_daily_plan_never_exceeds_an_uneven_share(monkeypatch, canonical_patches):
    """2.52 m³ on 2 ha is 0.126 mm: published at 2 decimals it must read 0.12, never 0.13."""
    from decimal import Decimal

    remaining = Decimal("2.52")
    out, _ = _well_field_recommendation(monkeypatch, _aquifer_plan(str(remaining)))
    assert out.get("mode") == "operational", out
    decision = out["decision"]
    area = Decimal(_AREA_HA)
    for key in ("first_action_depth_mm", "horizon_total_irrigation_mm"):
        assert Decimal(str(decision[key])) * area * 10 <= remaining, (key, decision[key])
    for key in ("recommended_gross_water_m3_per_ha", "horizon_total_water_m3_per_ha"):
        assert Decimal(str(decision[key])) * area <= remaining, (key, decision[key])
    assert decision["horizon_total_irrigation_mm"] == 0.12
    assert out["facts_provenance"]["aquifer_allocation"]["planned_groundwater_m3"] <= 2.52


def test_forecast_rain_under_the_balance_is_not_operational(canonical_patches):
    """Forecast precipitation booked into the ledger (rain_source='forecast') and not yet
    confirmed makes depletion a lower bound: the state says so and is not operational."""
    from api.canonical_water_state import resolve_canonical_water_state

    wet = {
        "ledger_date": datetime.now(UTC).date() - timedelta(days=1),
        "decision": "auto:daily_balance",
        "created_by": "water-balance-auto",
        "rain_source": "forecast",
        "rain_mm": 25.0,
        "depletion_mm": 20.0,
        "taw_mm": 100.0,
    }
    state = asyncio.run(
        resolve_canonical_water_state(
            FakeConn(chain=[{**wet, "rain_mm": 0.0}, wet]), tenant_id="tenant-1", field_id="fld-1"
        )
    )
    assert state.operational_eligible is False
    assert any("forecast_rain" in limitation for limitation in state.limitations)
    assert state.evidence["forecast_rain_in_chain"]["forecast_rain_mm"] == 25.0
    # positive control: confirmed rain keeps the state operational
    dry = asyncio.run(
        resolve_canonical_water_state(
            FakeConn(chain=[{**wet, "rain_source": "reanalysis"}]),
            tenant_id="tenant-1",
            field_id="fld-1",
        )
    )
    assert dry.operational_eligible is True
